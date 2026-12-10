from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
import requests
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from django.urls import reverse

from .models import Organization, Report
from .forms import ReportsForm
from .services import analytics
from .services.database_gov import send_black_list_ip
from .services.pdf import build_report_pdf


class ReportPdfGenerationTests(SimpleTestCase):
    def test_report_pdf_handles_markup_characters_and_empty_optional_fields(self):
        report = SimpleNamespace(
            detection_date=datetime(2026, 10, 22),
            attack_type='Attack & <details>',
            source_ip='192.0.2.1',
            destination_ip='192.0.2.2',
            detection_tool='WAF',
            short_description='Description with <tags> & symbols',
            methods='',
            protocols_ports='',
            risk_assessment='Низкая',
            potential_impact='',
            host='example.test',
            data_or_payload='',
            response_actions='First line\nSecond line',
            cve='',
        )

        pdf = build_report_pdf(report)

        self.assertTrue(pdf.getvalue().startswith(b'%PDF-'))

    def test_report_pdf_is_generated_without_persisting_a_file(self):
        report = Report(
            pk=123,
            detection_date=datetime(2026, 10, 22),
            attack_type='Test attack',
            source_ip='192.0.2.1',
            destination_ip='192.0.2.2',
            detection_tool='WAF',
            short_description='Test description',
            organization=None,
        )

        pdf = build_report_pdf(report)

        self.assertTrue(pdf.getvalue().startswith(b'%PDF-'))
        self.assertFalse(report.pdf_file.name)

    def test_missing_required_fields_are_reported_by_the_bound_form(self):
        with patch('reports.forms.Pattern.objects.all', return_value=[]):
            form = ReportsForm(data={})

        self.assertFalse(form.is_valid())
        self.assertIn('detection_date', form.errors)
        self.assertIn('source_ip', form.errors)
        self.assertIn('destination_ip', form.errors)
        self.assertIn('detection_tool', form.errors)
        self.assertIn('short_description', form.errors)


class AnalyticsPeriodTests(SimpleTestCase):
    def test_date_only_end_covers_the_whole_day(self):
        start, end = analytics.parse_period('2026-10-01', '2026-10-02')

        self.assertEqual((start.hour, start.minute), (0, 0))
        self.assertEqual((end.day, end.hour, end.minute), (2, 23, 59))

    def test_invalid_date_raises_value_error(self):
        with self.assertRaises(ValueError):
            analytics.parse_period('not-a-date', None)

    def test_split_top_sums_the_rest(self):
        rows = [(f'a{i}', 1) for i in range(12)]

        top, others = analytics.split_top(rows)

        self.assertEqual(len(top), 10)
        self.assertEqual(others, 2)


class LoginRequiredTests(SimpleTestCase):
    def test_anonymous_user_is_redirected_to_login(self):
        for name in ('reports:report_list', 'reports:report_analytics', 'reports:attack_risc',
                     'reports:report_monthly', 'reports:report_monthly_export', 'reports:same_ip_today'):
            response = self.client.get(reverse(name))

            self.assertEqual(response.status_code, 302, name)
            self.assertTrue(response['Location'].startswith('/user/login/'), name)


class SameIpTodayTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='analyst', password='x')
        self.client.force_login(self.user)
        self.url = reverse('reports:same_ip_today')

    def _report(self, source_ip, created=None):
        report = Report.objects.create(
            user=self.user, detection_date=timezone.now(), source_ip=source_ip,
            destination_ip='10.0.0.1', detection_tool='WAF', short_description='x',
            attack_type='SQLi',
        )
        if created:
            Report.objects.filter(pk=report.pk).update(created_date=created)
        return report

    def test_returns_only_todays_reports_with_same_ip(self):
        today = self._report('1.2.3.4')
        self._report('1.2.3.4', created=timezone.now() - timedelta(days=1))
        self._report('5.6.7.8')

        response = self.client.get(self.url, {'ip': '1.2.3.4'})

        self.assertEqual(response.status_code, 200)
        reports = response.json()['reports']
        self.assertEqual([r['id'] for r in reports], [today.pk])
        self.assertEqual(reports[0]['attack_type'], 'SQLi')

    def test_invalid_ip_returns_400(self):
        response = self.client.get(self.url, {'ip': 'not-an-ip'})
        self.assertEqual(response.status_code, 400)


class StaticReportTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='analyst', password='x')
        self.client.force_login(self.user)
        self.url = reverse('reports:static_reports')
        org = Organization.objects.create(name_en='ADM', name_ru='УДП')
        Report.objects.create(
            user=self.user, organization=org, detection_date=timezone.now(), source_ip='1.2.3.4',
            destination_ip='10.0.0.1', detection_tool='WAF', short_description='x',
            risk_assessment='Высокая',
        )

    def test_without_dates_returns_todays_stats_without_file(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertNotIn('file', data)
        self.assertEqual(data['reports']['analyst'], {'ADM': {'Высокая': 1}})

    def test_date_only_end_includes_the_whole_day(self):
        today = timezone.localdate().isoformat()
        response = self.client.get(self.url, {'start': today, 'end': today})
        self.assertIn('analyst', response.json()['reports'])

    def test_download_adds_xlsx_file(self):
        response = self.client.get(self.url, {'download': '1'})
        self.assertEqual(response.json()['file']['filename'], 'report_kcokb.xlsx')

    def test_invalid_date_returns_400(self):
        response = self.client.get(self.url, {'start': 'bad'})
        self.assertEqual(response.status_code, 400)


class StatReportXlsxTests(TestCase):
    def test_all_departments_are_written_to_their_columns(self):
        from openpyxl import load_workbook
        from .services.stat_report import create_stat_report

        user = get_user_model().objects.create_user(username='analyst', password='x')
        data = {'analyst': {
            'GP': {'Критическая': 1, 'Высокая': 2, 'Низкая': 3},
            'MID': {'Средняя': 4},
            'ADM': {'Высокая': 5},
        }}
        today = timezone.now()
        ws = load_workbook(create_stat_report(data, start=today, end=today))['Лист1']

        row = 7  # первая строка сотрудников
        self.assertEqual(ws[f'B{row}'].value, user.username)
        self.assertEqual([ws[f'{c}{row}'].value for c in 'DEFGHIJKLMNO'],
                         [0, 0, 0, 0, 0, 0, 3, 3, 0, 4, 5, 0])


@override_settings(DATABASE_GOV_API_URL='http://db.example/', DATABASE_GOV_USERNAME='u@example.com',
                   DATABASE_GOV_PASSWORD='p')
class SendBlackListIpTests(TestCase):
    def _report(self, country='Russia'):
        return SimpleNamespace(
            pk=1, source_ip='10.0.0.1', country=country,
            detection_date=timezone.make_aware(datetime(2026, 12, 1, 10, 30)),
        )

    @patch('reports.services.database_gov.requests.post')
    def test_gets_token_and_posts_ip(self, post):
        post.return_value.json.return_value = {'access': 'tok'}

        self.assertTrue(send_black_list_ip(self._report()))

        login_call, ip_call = post.call_args_list
        self.assertEqual(login_call.args[0], 'http://db.example/api/token/pair')
        self.assertEqual(login_call.kwargs['json'], {'email': 'u@example.com', 'password': 'p'})
        self.assertEqual(ip_call.args[0], 'http://db.example/api/cti/black-list-ip')
        self.assertEqual(ip_call.kwargs['headers'], {'Authorization': 'Bearer tok'})
        body = ip_call.kwargs['json']
        self.assertEqual(body['ip_source'], '10.0.0.1')
        self.assertEqual(body['country_source'], 'Russia')
        self.assertTrue(body['attack_date'].startswith('2026-12-01T10:30:00'))

    @patch('reports.services.database_gov.requests.post')
    def test_report_without_country_is_not_sent(self, post):
        self.assertFalse(send_black_list_ip(self._report(country='')))
        post.assert_not_called()

    @patch('reports.services.database_gov.requests.post')
    def test_request_errors_are_not_raised(self, post):
        post.side_effect = requests.ConnectionError('down')
        self.assertFalse(send_black_list_ip(self._report()))

    @override_settings(DATABASE_GOV_API_URL='')
    @patch('reports.services.database_gov.requests.post')
    def test_empty_url_disables_sending(self, post):
        self.assertFalse(send_black_list_ip(self._report()))
        post.assert_not_called()
