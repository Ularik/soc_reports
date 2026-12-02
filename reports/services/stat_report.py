from copy import copy
from io import BytesIO

from django.conf import settings
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from user.models import CustomUser

TEMPLATE_PATH = settings.BASE_DIR / 'reports' / 'stat_rep_template' / 'pattern.xlsx'


# Organization.name_en -> столбцы (Н = Критическая+Высокая, М = Средняя+Низкая)
ORG_COLUMNS = {
    'FIN': ('D', 'E'),   # МФ
    'GTS': ('F', 'G'),   # ГТС
    'GNS': ('H', 'I'),   # ГНС
    'GP': ('J', 'K'),    # ГП "Инфоком"
    'MID': ('L', 'M'),   # МИД
    'ADM': ('N', 'O'),   # УДП КР
}


def create_stat_report(data, start, end):
    workbook = load_workbook(TEMPLATE_PATH)
    ws = workbook['Лист1']  # Указываем имя листа

    start_day, start_month = start.day, start.month
    end_day, end_month = end.day, end.month
    year = end.year

    ws['A2'] = (f'СТАТИСТИЧЕСКАЯ ФОРМА ОТЧЕТНОСТИ по мониторингу SOC "1" отдела КЦОКБ за период с '
                f'{start_day}.{start_month}.{year} по {end_day}.{end_month}.{year}')

    users = CustomUser.objects.all()

    # В шаблоне столбцы ГП "Инфоком" и МИД объединены с текстовыми пометками —
    # убираем их, чтобы записать количество отчётов.
    for merged in ('J7:K10', 'L7:M10'):
        if merged in {str(rng) for rng in ws.merged_cells.ranges}:
            ws.unmerge_cells(merged)
            ws[merged.split(':')[0]] = None

    start_row = 6  # внутри excel начинаем заполнять поля с 6 строки

    for i, usr in enumerate(users, 1):
        row = start_row + i    # номер строки

        if i > 4:
            ws.insert_rows(row)
            # Копируем стиль со строки выше
            for col in range(1, ws.max_column + 1):
                col_letter = get_column_letter(col)
                cell_above = ws[f'{col_letter}{row - 1}']
                cell_new = ws[f'{col_letter}{row}']
                cell_new._style = copy(cell_above._style)

        ws['A' + str(row)] = i  # заполняем числами нумерацию в первом столбце
        ws['B' + str(row)] = usr.username_ru if usr.username_ru else usr.username  # заполняем имя пользователя во втором столбце

        # по умолчанию нули во всех столбцах ведомств, затем — реальные значения
        for high_col, low_col in ORG_COLUMNS.values():
            ws[f'{high_col}{row}'] = 0
            ws[f'{low_col}{row}'] = 0

        for org, risk_assessment_dict in (data.get(usr.username) or {}).items():
            if org not in ORG_COLUMNS:
                continue
            high_col, low_col = ORG_COLUMNS[org]
            ws[f'{high_col}{row}'] = (risk_assessment_dict.get('Критическая', 0)
                                      + risk_assessment_dict.get('Высокая', 0))
            ws[f'{low_col}{row}'] = (risk_assessment_dict.get('Средняя', 0)
                                     + risk_assessment_dict.get('Низкая', 0))

    min_rows_count = 4
    if len(users) > 4:
        min_rows_count += len(users) - min_rows_count

    row_for_results = start_row + 1 + min_rows_count   # строка для подсчета итогов всех строк
        # Суммирование по столбцам
    for col in range(4, 21):    # 4, 21 столбцы с количеством отчетов
        col_letter = get_column_letter(col)
        formula = f"=SUM({col_letter}{start_row + 1}:{col_letter}{start_row + len(users)})"
        ws.cell(row=row_for_results, column=col).value = formula

    # Сохранение файла
    # Сохранение файла в память
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output
