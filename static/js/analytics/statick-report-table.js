// Статистический отчет по работе: таблица заполняется сразу при открытии страницы,
// Excel-файл скачивается отдельной кнопкой.
(function () {
    const form = document.querySelector('#static-report-form');
    const downloadBtn = document.querySelector('#static-report-download');
    const tbody = document.getElementById('reportBody');
    const tfoot = document.getElementById('reportTotal');
    if (!form || !tbody) return;

    const url = `${window.location.origin}/analytics-static-reports/`;

    // Порядок ведомств — как в заголовке таблицы; коды — Organization.name_en,
    // те же, что использует stat_report.py при заполнении Excel.
    const ORG_ORDER = ['FIN', 'GTS', 'GNS', 'GP', 'MID', 'ADM'];
    // Столбцы без данных в системе (как в Excel): Лож. (SOC), СФ Н/М и ФОМС Н/М (IRP),
    // ДЗ, Рапорты, Официальные письма, Иные мероприятия
    const EXTRA_COLUMNS = 9;
    const COLUMNS_COUNT = 3 + ORG_ORDER.length * 2 + EXTRA_COLUMNS + 1;

    function td(value) {
        const cell = document.createElement('td');
        cell.textContent = value;
        return cell;
    }

    function messageRow(text) {
        tbody.replaceChildren();
        if (tfoot) tfoot.replaceChildren();
        const tr = document.createElement('tr');
        const cell = td(text);
        cell.colSpan = COLUMNS_COUNT;
        cell.className = 'text-center text-muted';
        tr.appendChild(cell);
        tbody.appendChild(tr);
    }

    function renderTable(reports) {
        const users = Object.entries(reports);
        if (!users.length) {
            messageRow('За выбранный период отчетов нет');
            return;
        }
        tbody.replaceChildren();
        // Итоги по столбцам ведомств (Н, М) и общее число отчетов
        const orgTotals = ORG_ORDER.map(() => [0, 0]);
        let grandTotal = 0;

        users.forEach(([username, depts], index) => {
            const tr = document.createElement('tr');
            // №, ФИО, Проанализированные правила
            tr.append(td(index + 1), td(username === 'null' ? '—' : username), td(''));

            ORG_ORDER.forEach((code, i) => {
                const risks = depts[code] || {};
                // Критическая + Высокая = "Н", Средняя + Низкая = "М" (как в Excel)
                const high = (risks['Критическая'] || 0) + (risks['Высокая'] || 0);
                const low = (risks['Средняя'] || 0) + (risks['Низкая'] || 0);
                orgTotals[i][0] += high;
                orgTotals[i][1] += low;
                tr.append(td(high), td(low));
            });

            for (let i = 0; i < EXTRA_COLUMNS; i++) tr.appendChild(td(0));

            // Все отчеты сотрудника за период, включая организации вне столбцов таблицы
            const userTotal = Object.values(depts).reduce(
                (sum, risks) => sum + Object.values(risks).reduce((a, b) => a + b, 0), 0);
            grandTotal += userTotal;
            const totalCell = td(userTotal);
            totalCell.className = 'fw-bold';
            tr.appendChild(totalCell);

            tbody.appendChild(tr);
        });

        if (tfoot) {
            const tr = document.createElement('tr');
            tr.className = 'fw-bold';
            const label = td('Итого');
            label.colSpan = 3;
            tr.appendChild(label);
            orgTotals.forEach(([high, low]) => tr.append(td(high), td(low)));
            for (let i = 0; i < EXTRA_COLUMNS; i++) tr.appendChild(td(0));
            tr.appendChild(td(grandTotal));
            tfoot.replaceChildren(tr);
        }
    }

    async function fetchStats(download) {
        const params = new URLSearchParams(new FormData(form));
        if (download) params.set('download', '1');
        const response = await fetch(`${url}?${params}`);
        if (!response.ok) throw new Error('Ошибка при получении данных');
        return response.json();
    }

    function saveFile(file) {
        const byteCharacters = atob(file.content);
        const bytes = new Uint8Array(byteCharacters.length);
        for (let i = 0; i < byteCharacters.length; i++) {
            bytes[i] = byteCharacters.charCodeAt(i);
        }
        const link = document.createElement('a');
        link.href = URL.createObjectURL(new Blob([bytes], { type: file.content_type }));
        link.download = file.filename;
        link.click();
        URL.revokeObjectURL(link.href);
    }

    async function loadTable() {
        messageRow('Загрузка…');
        try {
            renderTable((await fetchStats(false)).reports);
        } catch (err) {
            messageRow('Не удалось загрузить данные');
        }
    }

    form.addEventListener('submit', (e) => {
        e.preventDefault();
        loadTable();
    });

    if (downloadBtn) {
        downloadBtn.addEventListener('click', async () => {
            downloadBtn.disabled = true;
            try {
                const data = await fetchStats(true);
                renderTable(data.reports);
                saveFile(data.file);
            } catch (err) {
                messageRow('Не удалось сформировать файл');
            } finally {
                downloadBtn.disabled = false;
            }
        });
    }

    loadTable();
})();
