"""Интеграция с «Единой базой киберугроз» (DATABASE_GOV_API_URL).

Все POST-ручки сервиса создают запись или обновляют существующую (IP — по адресу,
CVE — по паре CVE + сигнатура), поэтому повторная отправка безопасна.
"""
import logging
import re
from typing import NamedTuple
from zoneinfo import ZoneInfo

import requests
from django.conf import settings
from django.contrib import messages
from django.utils import timezone

logger = logging.getLogger('reports')

TIMEOUT = 10
# сервис принимает даты по Бишкеку без указания пояса
SERVICE_TZ = ZoneInfo('Asia/Bishkek')
CVE_RE = re.compile(r'^CVE-\d{4}-\d{4,}$')


class DatabaseGovError(Exception):
    """Ошибка обращения к сервису; текст пригоден для показа пользователю."""


class Notice(NamedTuple):
    """Уведомление для пользователя о результате отправки. level — уровень django.contrib.messages."""
    level: int
    text: str


def _base_url():
    return settings.DATABASE_GOV_API_URL.rstrip('/')


def _format_detail(detail):
    if isinstance(detail, dict):
        # ошибки валидации модели: {"поле": ["сообщение", ...]}
        return '; '.join(
            f"{field}: {' '.join(map(str, errors)) if isinstance(errors, list) else errors}"
            for field, errors in detail.items()
        )
    if isinstance(detail, list):
        # ошибки схемы ninja: [{"loc": [...], "msg": "..."}]
        return '; '.join(str(item.get('msg', item)) if isinstance(item, dict) else str(item) for item in detail)
    return str(detail)


def _error_text(err):
    response = getattr(err, 'response', None)
    if response is None:
        if isinstance(err, requests.ConnectionError):
            return 'сервис недоступен'
        if isinstance(err, requests.Timeout):
            return 'сервис не ответил вовремя'
        return str(err)
    if response.status_code == 401:
        return 'ошибка авторизации (проверьте DATABASE_GOV_USERNAME/PASSWORD)'
    try:
        detail = _format_detail(response.json().get('detail', response.text))
    except (ValueError, AttributeError):
        detail = response.text[:200]
    return f'HTTP {response.status_code}: {detail}'


def _post(path, body):
    """Получает JWT и отправляет body на path.

    Возвращает True, если запись создана (201), и False, если обновлена существующая (200).
    Бросает DatabaseGovError.
    """
    base_url = _base_url()
    if not base_url:
        raise DatabaseGovError('DATABASE_GOV_API_URL не задан')
    try:
        login_response = requests.post(
            f'{base_url}/api/token/pair',
            json={
                'email': settings.DATABASE_GOV_USERNAME,
                'password': settings.DATABASE_GOV_PASSWORD,
            },
            timeout=TIMEOUT,
        )
        login_response.raise_for_status()
        access_token = login_response.json()['access']

        response = requests.post(
            f'{base_url}{path}',
            json=body,
            headers={'Authorization': f'Bearer {access_token}'},
            timeout=TIMEOUT,
        )
        response.raise_for_status()
        return response.status_code == 201
    except (requests.RequestException, KeyError, ValueError) as err:
        raise DatabaseGovError(_error_text(err)) from err


def split_cves(value):
    """'cve-2021-41773, CVE-2021-42013' -> ['CVE-2021-41773', 'CVE-2021-42013'] (без повторов)."""
    result = []
    for item in re.split(r'[,;\s]+', value or ''):
        item = item.strip().upper()
        if item and item not in result:
            result.append(item)
    return result


def format_attack_date(value):
    """datetime -> 'YYYY-MM-DDTHH:MM:SS' по Бишкеку (UTC+6), как требует схема BlackListIPIn:
    без часового пояса и долей секунды."""
    if timezone.is_aware(value):
        value = timezone.localtime(value, SERVICE_TZ)
    return value.replace(microsecond=0, tzinfo=None).isoformat()


def send_black_list_ip(report):
    """Отправляет IP источника угрозы в black-list-ip.

    Ошибки не пробрасываются: создание отчёта не должно зависеть от доступности сервиса.
    Возвращает список уведомлений для пользователя (пустой, если интеграция отключена).
    """
    if not _base_url():
        logger.info('DATABASE_GOV_API_URL не задан, IP отчёта %s не отправлен', report.pk)
        return []

    ip = report.source_ip
    country = (report.country or '').strip()
    if not country:
        # country_source в сервисе обязателен
        logger.warning('У отчёта %s не указана страна, IP %s не отправлен в базу киберугроз', report.pk, ip)
        return [Notice(messages.WARNING, f'База IP: IP {ip} не отправлен — не указана страна')]

    try:
        created = _post('/api/cti/black-list-ip', {
            'ip_source': ip,
            'country_source': country[:50],
            'attack_date': format_attack_date(report.detection_date),
        })
    except DatabaseGovError as err:
        logger.error('Не удалось отправить IP отчёта %s в базу киберугроз: %s', report.pk, err)
        return [Notice(messages.ERROR, f'База IP: не удалось отправить IP {ip}: {err}')]

    logger.info('IP %s отчёта %s отправлен в базу киберугроз (%s)', ip, report.pk,
                'создан' if created else 'обновлён')
    if created:
        return [Notice(messages.SUCCESS, f'База IP: IP {ip} добавлен')]
    return [Notice(messages.SUCCESS, f'База IP: IP {ip} уже был в базе, запись обновлена')]


def send_report_cti(report):
    """Создаёт записи threat-list по отчёту: по одной на каждую CVE отчёта.

    Сигнатура — весь payload отчёта, описание и меры реагирования — краткое описание
    и реагирование из отчёта. Если CVE в отчёте нет, ничего не отправляется.
    Ошибки не пробрасываются: создание отчёта не должно зависеть от доступности сервиса.
    Возвращает список уведомлений для пользователя (пустой, если отправлять нечего).
    """
    cves = split_cves(report.cve)
    if not cves:
        logger.info('В отчёте %s нет CVE — в базу сигнатур ничего не отправлено', report.pk)
        return []
    if not _base_url():
        logger.info('DATABASE_GOV_API_URL не задан, CVE отчёта %s не отправлены', report.pk)
        return []

    notices = []
    invalid = [cve for cve in cves if not CVE_RE.match(cve)]
    if invalid:
        logger.warning('Отчёт %s: CVE неверного формата пропущены: %s', report.pk, ', '.join(invalid))
        notices.append(Notice(messages.WARNING, 'База сигнатур: пропущены CVE неверного формата '
                                                f'(ожидается CVE-ГГГГ-NNNN): {", ".join(invalid)}'))
        cves = [cve for cve in cves if cve not in invalid]
        if not cves:
            return notices

    signature = (report.data_or_payload or '').strip() or None
    description = (report.short_description or '').strip()
    response_measures = (report.response_actions or '').strip()

    if not description or not response_measures:
        # оба поля в сервисе обязательны
        logger.warning('В отчёте %s не заполнено краткое описание или реагирование, CVE не отправлены',
                       report.pk)
        notices.append(Notice(messages.WARNING, 'База сигнатур: запись не создана — '
                                                'не заполнено краткое описание или реагирование'))
        return notices

    created, updated = [], []
    for cve in cves:
        try:
            (created if _post('/api/cti/threat-list', {
                'cve': cve,
                'signature': signature,
                'description': description,
                'response_measures': response_measures,
            }) else updated).append(cve)
        except DatabaseGovError as err:
            logger.error('Не удалось отправить CVE %s отчёта %s в базу киберугроз: %s', cve, report.pk, err)
            notices.append(Notice(messages.ERROR, f'База сигнатур: не удалось отправить {cve}: {err}'))

    logger.info('Отчёт %s: в базе киберугроз созданы записи CVE: %s; обновлены: %s',
                report.pk, created or '-', updated or '-')
    if created:
        notices.append(Notice(messages.SUCCESS, f'База сигнатур: созданы записи: {", ".join(created)}'))
    if updated:
        notices.append(Notice(messages.SUCCESS,
                              f'База сигнатур: уже были в базе, записи обновлены: {", ".join(updated)}'))
    return notices
