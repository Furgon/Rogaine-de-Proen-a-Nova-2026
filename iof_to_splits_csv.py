#!/usr/bin/env python3
"""
Конвертер протокола IOF XML 3.0 (MeOS) -> CSV для RogainingRoutes (splits_csv.py).

    python3 iof_to_splits_csv.py splits_rogainePN.xml -o splits.csv
    python3 iof_to_splits_csv.py splits_rogainePN.xml -o splits_btt.csv --course "Comp. BTT"
    python3 iof_to_splits_csv.py splits_rogainePN.xml --no-remap   # без исправления кодов

Потом:
    ./rogainingroutes splits.csv -c coords.csv -m map.jpg -x ... -y ...

Формат выходного CSV (разделитель ;), одна строка на участника; нужен splits_csv.py
с team_name в колонке 4 и разбором "Фамилия, Имя" (версия в архиве):
    0 место | 1 "Фамилия, Имя" участника | 2 группа | 3 номер | 4 название команды | 5 время H:MM:SS |
    6 очки без штрафа | 7 штраф | 8 итоговые очки | 9 - | 10 время старта HH:MM:SS |
    11.. тройки: код КП ; (пусто) ; абсолютное время отметки HH:MM:SS
"""

import argparse
import csv
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

NS = {'i': 'http://www.orienteering.org/datastandard/3.0'}

# ---------------------------------------------------------------------------
# БЛОК ИСПРАВЛЕНИЯ КОДОВ КП
#
# "Tivemos um erro na atribuição dos códigos das estações 82 a 85
#  (82 tinha o código 81, 83 era 82, ... 85 era 84)"
#
# Станция на КП 82 писала код 81, на КП 83 — 82, на КП 84 — 83, на КП 85 — 84.
# Поэтому записанный код переводим в настоящий номер КП.
# КП 81 на местности не было, так что код 81 однозначно означает КП 82.
# Замена делается одновременно (не цепочкой): 81->82, а не 81->82->83->...
# Если для другого старта понадобится другая путаница, правится только этот словарь.
# ---------------------------------------------------------------------------
CODE_REMAP = {
    81: 82,
    82: 83,
    83: 84,
    84: 85,
}


# ---------------------------------------------------------------------------
# БЛОК РУЧНЫХ ОТМЕТОК
#
# КП, которые команда реально взяла, но отметки в протоколе MeOS нет
# (не сработал чип/станция). Добавляются только в маршрут для карты;
# официальные очки и места НЕ меняются.
# Формат: (группа, команда): [(КП, после_какого_КП), ...]
# Время отметки интерполируется по расстоянию между соседними КП
# (нужен --coords), без координат — середина интервала.
# ---------------------------------------------------------------------------
MANUAL_PUNCHES = {
    # пример: ('P-HE', '.COM'): [(85, 92)],
}


def fix_control_code(code, remap):
    """Записанный станцией код -> настоящий номер КП."""
    return remap.get(code, code)


# ---------------------------------------------------------------------------
# Чтение IOF XML
# ---------------------------------------------------------------------------

def text(el, path, default=None):
    node = el.find(path, NS)
    return node.text if node is not None and node.text is not None else default


def parse_dt(s):
    # '2026-12-01T10:45:00+00:00'
    return datetime.fromisoformat(s)


def fmt_duration(seconds):
    seconds = int(round(seconds))
    return f'{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}'


def fmt_clock(dt):
    return dt.strftime('%H:%M:%S')


def member_punches(result, remap):
    """Список (секунды от старта, код КП) одного участника, коды уже исправлены."""
    punches = []
    for st in result.findall('i:SplitTime', NS):
        code = text(st, 'i:ControlCode')
        t = text(st, 'i:Time')
        if code is None or t is None:   # пропущенная отметка (status="Missing")
            continue
        punches.append((int(float(t)), fix_control_code(int(code), remap)))
    return punches


def merge_team_punches(members_punches, window):
    """
    Объединяет отметки всех участников команды в один маршрут.
    Участники отмечаются на одном КП с разницей в несколько секунд, а иногда
    кто-то забывает отметиться. Поэтому берём все отметки, сортируем по времени
    и склеиваем одинаковые коды, если между ними не больше `window` секунд.
    Повторные посещения КП (пробегание через КП позже) остаются в маршруте.
    """
    allp = sorted(p for mp in members_punches for p in mp)
    route = []
    last_seen = {}   # код -> время последней принятой отметки
    for t, code in allp:
        if code in last_seen and t - last_seen[code] <= window:
            continue
        route.append((t, code))
        last_seen[code] = t
    return route


def add_manual_punches(route, extra, finish_t, coords):
    """Вставляет ручные отметки в маршрут [(t, code)] после указанного КП."""
    import math
    route = list(route)
    for code, after in extra:
        idx = next((i for i, (_, c) in enumerate(route) if c == after), None)
        if idx is None:
            print(f'  ручная отметка {code}: КП {after} нет в маршруте, пропущено', file=sys.stderr)
            continue
        t0 = route[idx][0]
        t1, nxt = (route[idx + 1][0], route[idx + 1][1]) if idx + 1 < len(route) else (finish_t, 'start')
        frac = 0.5
        if coords and after in coords and code in coords and nxt in coords:
            d1 = math.dist(coords[after], coords[code])
            d2 = math.dist(coords[code], coords[nxt])
            frac = d1 / (d1 + d2) if d1 + d2 else 0.5
        route.insert(idx + 1, (int(t0 + (t1 - t0) * frac), code))
    return route


def load_coords(path):
    coords = {}
    with open(path, newline='') as f:
        for row in csv.reader(f):
            if len(row) >= 3 and row[0] != 'rotate_angle':
                key = int(row[0]) if row[0].isdigit() else row[0]
                coords[key] = (float(row[1]), float(row[2]))
    return coords


def convert(xml_path, remap, course_filter=None, include_nonok=False, window=120,
            manual=None, coords=None):
    root = ET.parse(xml_path).getroot()
    event_title = text(root, 'i:Event/i:Name', '')
    rows = []
    stats = {'teams': 0, 'skipped': [], 'remapped': 0, 'manual': [], 'nonok': []}

    for cr in root.findall('i:ClassResult', NS):
        group = text(cr, 'i:Class/i:Name', '')
        for tr in cr.findall('i:TeamResult', NS):
            team_name = text(tr, 'i:Name', '').strip() or '?'
            bib = text(tr, 'i:BibNumber') or text(tr, 'i:EntryId', '')
            results = [m.find('i:Result', NS) for m in tr.findall('i:TeamMemberResult', NS)]
            results = [r for r in results if r is not None]
            if not results:
                continue

            course = text(results[0], 'i:Course/i:Name', '')
            if course_filter and course != course_filter:
                continue

            status = text(results[0], 'i:Status', '')
            if status != 'OK' and not include_nonok:
                stats['skipped'].append(f'{group} {team_name} ({status})')
                continue

            start = parse_dt(text(results[0], 'i:StartTime'))
            time_s = max(int(float(text(r, 'i:Time', 0))) for r in results)
            # Score в MeOS — итог после штрафа; берём лучшего участника
            # (у одной команды в BTT-MXE очки участников различаются).
            best = max(results, key=lambda r: int(text(r, "i:Score[@type='Score']", 0)))
            score = int(text(best, "i:Score[@type='Score']", 0))
            penalty = int(text(best, "i:Score[@type='Penalty']", 0))

            # Снятые команды (DSQ, DNF...) показываем с маршрутом, но в конце группы:
            # итог 0 очков, весь набранный счёт уходит в штраф, к названию — статус.
            if status != 'OK':
                short = {'Disqualified': 'DSQ', 'DidNotFinish': 'DNF',
                         'OverTime': 'OT', 'MissingPunch': 'MP'}.get(status, status)
                team_name = f'{team_name} ({short})'
                penalty = score + penalty
                score = 0
                stats['nonok'].append(f'{group} {team_name}')

            raw = [member_punches(r, {}) for r in results]
            fixed = [member_punches(r, remap) for r in results]
            stats['remapped'] += sum(a[1] != b[1] for ra, rb in zip(raw, fixed) for a, b in zip(ra, rb))
            route = merge_team_punches(fixed, window)
            if manual and (group, team_name) in manual and route:
                route = add_manual_punches(route, manual[(group, team_name)], time_s, coords)
                stats['manual'].append(f'{group} {team_name}: {[c for c, _ in manual[(group, team_name)]]}')
            if not route:   # splits_csv.py падает на команде без отметок
                stats['skipped'].append(f'{group} {team_name} (нет отметок)')
                continue

            # Одна строка на участника (общий номер = одна команда),
            # у всех одинаковый объединённый маршрут.
            members = []
            for m in tr.findall('i:TeamMemberResult', NS):
                fam = (text(m, 'i:Person/i:Name/i:Family', '') or '').strip()
                giv = (text(m, 'i:Person/i:Name/i:Given', '') or '').strip()
                if fam or giv:
                    members.append(f'{fam}, {giv}')
            if not members:
                members = [f'{team_name}, ']
            cps = []
            for t, code in route:
                cps += [code, '', fmt_clock(start + timedelta(seconds=t))]
            for name in members:
                rows.append([
                    '',                     # 0 место (splits_csv пересчитывает сам)
                    name,                   # 1 "Фамилия, Имя"
                    group,                  # 2
                    bib,                    # 3
                    team_name,              # 4 название команды
                    fmt_duration(time_s),   # 5
                    score + penalty,        # 6 очки без штрафа
                    penalty,                # 7
                    score,                  # 8 итог
                    '',                     # 9
                    fmt_clock(start),       # 10
                ] + cps)
            stats['teams'] += 1

    return event_title, rows, stats


def main():
    ap = argparse.ArgumentParser(description='IOF XML 3.0 (MeOS) -> CSV для RogainingRoutes')
    ap.add_argument('xml')
    ap.add_argument('-o', '--output', default='splits.csv')
    ap.add_argument('--course', help='Только одна дистанция, напр. "Comp. Pedestre", "Comp. BTT", "Sub15"')
    ap.add_argument('--no-remap', action='store_true', help='Не исправлять коды КП')
    ap.add_argument('--exclude-nonok', action='store_true',
                    help='Не включать DSQ/DNF и т.п. (по умолчанию они есть, в конце группы)')
    ap.add_argument('--merge-window', type=int, default=120,
                    help='Склеивать одинаковые отметки участников в пределах N секунд (по умолч. 120)')
    ap.add_argument('--coords', help='coords.csv (для интерполяции времени ручных отметок)')
    ap.add_argument('--no-manual', action='store_true', help='Не добавлять ручные отметки')
    a = ap.parse_args()

    remap = {} if a.no_remap else CODE_REMAP
    manual = {} if a.no_manual else MANUAL_PUNCHES
    coords = load_coords(a.coords) if a.coords else None
    title, rows, stats = convert(a.xml, remap, a.course, not a.exclude_nonok, a.merge_window,
                                 manual, coords)
    for s in stats['nonok']:
        print(f'  снята, показана в конце группы: {s}', file=sys.stderr)
    for s in stats['manual']:
        print(f'  ручные отметки: {s}', file=sys.stderr)

    with open(a.output, 'w', newline='', encoding='utf-8') as f:
        w = csv.writer(f, delimiter=';')
        w.writerow(['place', 'team', 'group', 'bib', '', 'time', 'points', 'penalty',
                    'total', '', 'start', 'cp...'])   # первую строку splits_csv пропускает
        w.writerow(['event_title', title])
        w.writerows(rows)

    print(f'{a.output}: команд {stats["teams"]}, исправлено отметок {stats["remapped"]}', file=sys.stderr)
    for s in stats['skipped']:
        print(f'  пропущено: {s}', file=sys.stderr)


if __name__ == '__main__':
    main()
