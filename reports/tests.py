from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib import messages
from django.contrib.auth import get_user_model
import requests
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from django.urls import reverse

from .models import Organization, Report
from .forms import ReportsForm
from .services import analytics
from .services.database_gov import Notice, send_black_list_ip, send_report_cti, split_cves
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

    def test_detection_date_accepts_date_with_time(self):
        with patch('reports.forms.Pattern.objects.all', return_value=[]):
            form = ReportsForm(data={'detection_date': '2026/12/11 08:44:25'})

        form.is_valid()
        self.assertNotIn('detection_date', form.errors)
        self.assertEqual(
            timezone.localtime(form.cleaned_data['detection_date']).replace(tzinfo=None),
            datetime(2026, 12, 11, 8, 44, 25),
        )

    def test_detection_date_rejects_other_formats(self):
        for value in ('2026/12/11', '2026/12/11 08:44', '11.12.2026 08:44:25'):
            with self.subTest(value=value), patch('reports.forms.Pattern.objects.all', return_value=[]):
                form = ReportsForm(data={'detection_date': value})
                form.is_valid()
                self.assertIn('detection_date', form.errors)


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


def _ok(post, status_code=201):
    """Ответ сервиса: токен при логине, status_code — у ручки создания."""
    post.return_value.json.return_value = {'access': 'tok'}
    post.return_value.status_code = status_code


@override_settings(DATABASE_GOV_API_URL='http://db.example/', DATABASE_GOV_USERNAME='u@example.com',
                   DATABASE_GOV_PASSWORD='p')
class SendBlackListIpTests(TestCase):
    def _report(self, country='Russia'):
        return SimpleNamespace(
            pk=1, source_ip='10.0.0.1', country=country,
            # 04:30:15.123 UTC = 10:30:15 по Бишкеку
            detection_date=datetime(2026, 12, 1, 4, 30, 15, 123000, tzinfo=dt_timezone.utc),
        )

    @patch('reports.services.database_gov.requests.post')
    def test_gets_token_and_posts_ip(self, post):
        _ok(post)

        self.assertEqual(send_black_list_ip(self._report()),
                         [Notice(messages.SUCCESS, 'База IP: IP 10.0.0.1 добавлен')])

        login_call, ip_call = post.call_args_list
        self.assertEqual(login_call.args[0], 'http://db.example/api/token/pair')
        self.assertEqual(login_call.kwargs['json'], {'email': 'u@example.com', 'password': 'p'})
        self.assertEqual(ip_call.args[0], 'http://db.example/api/cti/black-list-ip')
        self.assertEqual(ip_call.kwargs['headers'], {'Authorization': 'Bearer tok'})
        # формат по схеме BlackListIPIn: время Бишкека, без пояса и долей секунды
        self.assertEqual(ip_call.kwargs['json'], {
            'ip_source': '10.0.0.1',
            'country_source': 'Russia',
            'attack_date': '2026-12-01T10:30:15',
        })

    @patch('reports.services.database_gov.requests.post')
    def test_existing_ip_is_reported_as_updated(self, post):
        _ok(post, status_code=200)
        [notice] = send_black_list_ip(self._report())
        self.assertEqual(notice.level, messages.SUCCESS)
        self.assertIn('обновлена', notice.text)

    @patch('reports.services.database_gov.requests.post')
    def test_report_without_country_is_not_sent(self, post):
        for country in ('', '   ', None):
            [notice] = send_black_list_ip(self._report(country=country))
            self.assertEqual(notice.level, messages.WARNING)
        post.assert_not_called()

    @patch('reports.services.database_gov.requests.post')
    def test_country_is_trimmed_to_schema_limit(self, post):
        _ok(post)
        send_black_list_ip(self._report(country='  ' + 'x' * 60 + ' '))
        self.assertEqual(post.call_args.kwargs['json']['country_source'], 'x' * 50)

    @patch('reports.services.database_gov.requests.post')
    def test_request_errors_are_not_raised(self, post):
        post.side_effect = requests.ConnectionError('down')
        self.assertEqual(send_black_list_ip(self._report()),
                         [Notice(messages.ERROR, 'База IP: не удалось отправить IP 10.0.0.1: сервис недоступен')])

    @override_settings(DATABASE_GOV_API_URL='')
    @patch('reports.services.database_gov.requests.post')
    def test_empty_url_disables_sending(self, post):
        self.assertEqual(send_black_list_ip(self._report()), [])
        post.assert_not_called()


@override_settings(DATABASE_GOV_API_URL='http://db.example', DATABASE_GOV_USERNAME='u@example.com',
                   DATABASE_GOV_PASSWORD='p')
class SendReportCtiTests(TestCase):
    def _report(self, **kwargs):
        fields = dict(pk=1, cve='CVE-2021-41773, cve-2021-42013', data_or_payload='  GET /cgi-bin/.%2e/  ',
                      short_description='desc', response_actions='block')
        fields.update(kwargs)
        return SimpleNamespace(**fields)

    def _cti_bodies(self, post):
        return [c.kwargs['json'] for c in post.call_args_list if c.args[0].endswith('/api/cti/threat-list')]

    def test_split_cves(self):
        self.assertEqual(split_cves(' cve-2021-1234, CVE-2021-1234;CVE-2022-5678 '),
                         ['CVE-2021-1234', 'CVE-2022-5678'])
        self.assertEqual(split_cves(None), [])

    @patch('reports.services.database_gov.requests.post')
    def test_one_record_per_cve_with_payload_as_signature(self, post):
        _ok(post)

        self.assertEqual(send_report_cti(self._report()), [
            Notice(messages.SUCCESS, 'База сигнатур: созданы записи: CVE-2021-41773, CVE-2021-42013'),
        ])
        self.assertEqual(self._cti_bodies(post), [
            {'cve': 'CVE-2021-41773', 'signature': 'GET /cgi-bin/.%2e/',
             'description': 'desc', 'response_measures': 'block'},
            {'cve': 'CVE-2021-42013', 'signature': 'GET /cgi-bin/.%2e/',
             'description': 'desc', 'response_measures': 'block'},
        ])

    @patch('reports.services.database_gov.requests.post')
    def test_existing_records_are_reported_as_updated(self, post):
        _ok(post, status_code=200)
        [notice] = send_report_cti(self._report(cve='CVE-2021-41773'))
        self.assertEqual(notice, Notice(messages.SUCCESS,
                                        'База сигнатур: уже были в базе, записи обновлены: CVE-2021-41773'))

    @patch('reports.services.database_gov.requests.post')
    def test_without_cve_nothing_is_sent(self, post):
        _ok(post)
        self.assertEqual(send_report_cti(self._report(cve=None)), [])
        self.assertEqual(send_report_cti(self._report(cve='  ')), [])
        post.assert_not_called()

    @patch('reports.services.database_gov.requests.post')
    def test_only_invalid_cves_nothing_is_sent(self, post):
        [warning] = send_report_cti(self._report(cve='CVE-21-1'))
        self.assertEqual(warning.level, messages.WARNING)
        post.assert_not_called()

    @patch('reports.services.database_gov.requests.post')
    def test_invalid_cve_is_skipped_with_warning(self, post):
        _ok(post)
        warning, success = send_report_cti(self._report(cve='CVE-21-1, CVE-2021-41773'))
        self.assertEqual(warning.level, messages.WARNING)
        self.assertIn('CVE-21-1', warning.text)
        self.assertEqual(success.level, messages.SUCCESS)
        self.assertEqual([b['cve'] for b in self._cti_bodies(post)], ['CVE-2021-41773'])

    @patch('reports.services.database_gov.requests.post')
    def test_missing_required_fields(self, post):
        [warning] = send_report_cti(self._report(response_actions=''))
        self.assertEqual(warning.level, messages.WARNING)
        post.assert_not_called()

    @patch('reports.services.database_gov.requests.post')
    def test_validation_error_text_is_readable(self, post):
        error = requests.HTTPError(response=SimpleNamespace(
            status_code=422, text='', json=lambda: {'detail': {'signature': ['Слишком длинно']}}))
        post.return_value.json.return_value = {'access': 'tok'}
        post.return_value.raise_for_status.side_effect = [None, error]

        [notice] = send_report_cti(self._report(cve='CVE-2021-41773'))

        self.assertEqual(notice, Notice(
            messages.ERROR, 'База сигнатур: не удалось отправить CVE-2021-41773: HTTP 422: signature: Слишком длинно'))

    @patch('reports.services.database_gov.requests.post')
    def test_request_errors_are_not_raised(self, post):
        post.side_effect = requests.ConnectionError('down')
        notices = send_report_cti(self._report())
        self.assertEqual([n.level for n in notices], [messages.ERROR, messages.ERROR])


class ReportCreateSendsToDatabaseGovTests(TestCase):
    @patch('reports.views.send_report_cti')
    @patch('reports.views.send_black_list_ip')
    def test_report_creation_sends_ip_and_cve_and_shows_notices(self, send_ip, send_cti):
        send_ip.return_value = [Notice(messages.SUCCESS, 'База IP: IP 1.2.3.4 добавлен')]
        send_cti.return_value = [Notice(messages.ERROR, 'База сигнатур: не удалось отправить CVE-2021-41773')]
        user = get_user_model().objects.create_user(username='analyst', password='x')
        self.client.force_login(user)
        response = self.client.post(reverse('reports:report_new'), {
            'detection_date': '2026/12/01 10:30:00', 'country': 'Russia', 'source_ip': '1.2.3.4',
            'destination_ip': '10.0.0.1', 'detection_tool': 'IPS', 'short_description': 'desc',
            'risk_assessment': 'Низкая', 'cve': 'CVE-2021-41773', 'data_or_payload': 'sig',
            'response_actions': 'block',
        }, follow=True)

        report = Report.objects.get()
        send_ip.assert_called_once_with(report)
        send_cti.assert_called_once_with(report)
        self.assertEqual(
            [(m.level, m.message) for m in response.context['messages']],
            [(messages.SUCCESS, 'Отчет отправлен'),
             (messages.SUCCESS, 'База IP: IP 1.2.3.4 добавлен'),
             (messages.ERROR, 'База сигнатур: не удалось отправить CVE-2021-41773')],
        )
