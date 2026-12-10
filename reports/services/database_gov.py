import logging

import requests
from django.conf import settings
from django.utils import timezone

logger = logging.getLogger('reports')


def send_black_list_ip(report):
    """Отправляет IP источника угрозы в «Единую базу киберугроз» (black-list-ip).

    Сервис создаёт запись или обновляет существующую с тем же IP, поэтому повторная отправка безопасна.
    Ошибки не пробрасываются: создание отчёта не должно зависеть от доступности сервиса.
    Возвращает True при успешной отправке.
    """
    base_url = settings.DATABASE_GOV_API_URL.rstrip('/')
    if not base_url:
        logger.info('DATABASE_GOV_API_URL не задан, IP отчёта %s не отправлен', report.pk)
        return False

    if not report.country:
        # country_source в сервисе обязателен
        logger.warning('У отчёта %s не указана страна, IP %s не отправлен в базу киберугроз',
                       report.pk, report.source_ip)
        return False

    body = {
        'ip_source': report.source_ip,
        'country_source': report.country[:50],
        'attack_date': timezone.localtime(report.detection_date).isoformat(),
    }
    try:
        login_response = requests.post(
            f'{base_url}/api/token/pair',
            json={
                'email': settings.DATABASE_GOV_USERNAME,
                'password': settings.DATABASE_GOV_PASSWORD,
            },
            timeout=10,
        )
        login_response.raise_for_status()
        access_token = login_response.json()['access']

        response = requests.post(
            f'{base_url}/api/cti/black-list-ip',
            json=body,
            headers={'Authorization': f'Bearer {access_token}'},
            timeout=10,
        )
        response.raise_for_status()
    except (requests.RequestException, KeyError, ValueError) as err:
        logger.error(
            'Не удалось отправить IP отчёта %s в базу киберугроз: %r (ответ: %s)',
            report.pk, err, getattr(getattr(err, 'response', None), 'text', '-'),
        )
        return False

    logger.info('IP %s отчёта %s отправлен в базу киберугроз', report.source_ip, report.pk)
    return True
