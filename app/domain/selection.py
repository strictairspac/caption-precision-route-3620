"""精校人选：从校读票据的回读结果里挑选精校学员。

一张校读票据（evidence）登记本次抽检的行数与错行数，回读得分与
``assess_clip`` 使用同一取整算法：200 行只错 1 行回读满分，学员因此
进入精校；6 行错 1 行回读 83 分，错项看得见。精校只收回读错项率
（(100-得分)‰）不超过千分之三的学员，实际等于要求每张计入票据回读
满分；名额两个，其余候选补查另约时间。

精校资格完全由当前已发布票据现算，不落盘保存：撤票、换版或练习下架
后下一次读取立刻失效；同一批票据重复回放命中同一份记录（票据编号与
同课同片都去重），不会重复计分。发布切换失败时读取仍是旧版完整票据。
"""

from collections import defaultdict

QUOTA = 2
MAX_LOSS_PER_MILLE = 3
CHECKS_MIN = 6
CHECKS_MAX = 200
DEFAULT_EVIDENCE_DAYS = 30


def _score(checks, errors):
    # 与 mastery.check_score 相同的四舍五入；汇总多张票据后总行数可超过单张上限。
    return (100 * (checks - errors) + checks // 2) // checks


def readback_score(checks, errors):
    """单张票据的回读得分；无法回读的票据返回 None。"""
    if (type(checks) is not int or type(errors) is not int
            or not CHECKS_MIN <= checks <= CHECKS_MAX or not 0 <= errors <= checks):
        return None
    return _score(checks, errors)


def _ticket_score(row):
    """票据回读得分：优先按抽检行数与错行数现算，否则沿用已登记得分。"""
    if 'checks' in row or 'errors' in row:
        return readback_score(row.get('checks'), row.get('errors'))
    score = row.get('score')
    return score if type(score) is int and 0 <= score <= 100 else None


def _loss_per_mille(score):
    return (100 - score) * 10


def _active_lessons(records):
    return {row['id']: row for row in records
            if isinstance(row, dict) and row.get('kind') == 'lesson' and row.get('published')}


def _valid(row, lessons, policy, day):
    """票据仍可作为精校证据：已批准、量表未换、练习未换片且在有效日内。"""
    if row.get('status') != 'approved' or row.get('rubric_revision') != policy.get('revision'):
        return False
    lesson = lessons.get(row.get('lesson'))
    if lesson is None:
        return False
    if (lesson.get('revision') != row.get('lesson_revision')
            or lesson.get('asset') != row.get('asset') or lesson.get('skill') != row.get('skill')):
        return False
    window = policy.get('evidence_days')
    if type(window) is not int or window <= 0:
        window = DEFAULT_EVIDENCE_DAYS
    return type(row.get('day')) is int and day - window <= row['day'] <= day


def _counted(rows):
    """同课同片重复校读只保留一份计分证据：取该片最新的一张票。"""
    picks = {}
    for row in rows:
        key = (row.get('lesson'), row.get('asset'))
        stamp = (row.get('day', -1), row.get('id', ''))
        if key not in picks or stamp > picks[key][0]:
            picks[key] = (stamp, row)
    return sorted((row for _, row in picks.values()), key=lambda row: row['id'])


def _candidate(learner, rows):
    tickets = _counted(rows)
    scored = [(row['id'], _ticket_score(row)) for row in tickets]
    checks = sum(row.get('checks', 0) for row in tickets if type(row.get('checks')) is int)
    errors = sum(row.get('errors', 0) for row in tickets if type(row.get('errors')) is int)
    score = _score(checks, errors) if checks else min(value for _, value in scored)
    loss = max(_loss_per_mille(value) for _, value in scored)
    return {
        'learner': learner,
        'checks': checks,
        'errors': errors,
        'score': score,
        'loss_per_mille': loss,
        'eligible': loss <= MAX_LOSS_PER_MILLE,
        'admitted': False,
        'supplementary': None,
        'assets': len(tickets),
        'tickets': [ticket for ticket, _ in scored],
    }


def select(records, policy, day=None, quota=QUOTA):
    """列出精校人选、补查队列以及每名候选人的回读汇总。"""
    if type(quota) is not int or not 1 <= quota <= 8:
        raise ValueError('精校名额应在 1 至 8 之间')
    evidence = [row for row in records
                if isinstance(row, dict) and row.get('kind') == 'evidence']
    days = [row['day'] for row in evidence if type(row.get('day')) is int]
    if day is None:
        day = max(days) if days else 0
    if type(day) is not int or day < 0:
        raise ValueError('校读日无效')
    lessons = _active_lessons(records)
    by_learner = defaultdict(list)
    seen = set()
    for row in evidence:
        learner = row.get('learner')
        if not isinstance(learner, str) or not learner:
            continue
        if not _valid(row, lessons, policy, day):
            continue
        key = row.get('id')
        if not isinstance(key, str) or not key or key in seen:
            continue
        seen.add(key)
        if _ticket_score(row) is None:
            continue
        by_learner[learner].append(row)

    candidates = [_candidate(learner, rows) for learner, rows in by_learner.items()]
    candidates.sort(key=lambda item: (
        item['loss_per_mille'], -item['checks'], item['learner']))
    slots = 0
    for item in candidates:
        if item['eligible'] and slots < quota:
            item['admitted'] = True
            slots += 1

    supplementary = []
    for item in candidates:
        if item['admitted']:
            continue
        item['supplementary'] = 'quota_full' if item['eligible'] else 'rate_above_limit'
        supplementary.append({'learner': item['learner'], 'reason': item['supplementary'],
                              'recheck': 'separate_appointment'})

    return {
        'revision': policy.get('revision'),
        'day': day,
        'quota': quota,
        'admitted': [item['learner'] for item in candidates if item['admitted']],
        'supplementary': supplementary,
        'candidates': candidates,
    }


def elite_status(records, policy, actor, day=None):
    """查询上下文里单个学员的精校资格，供训练路线逐条解释。"""
    report = select(records, policy, day)
    for item in report['candidates']:
        if item['learner'] == actor:
            return {'candidate': True, 'qualified': item['admitted'],
                    'score': item['score'], 'checks': item['checks'],
                    'errors': item['errors'],
                    'loss_per_mille': item['loss_per_mille'],
                    'supplementary': item['supplementary']}
    for entry in report['supplementary']:
        if entry['learner'] == actor:
            return {'candidate': False, 'qualified': False, 'score': None,
                    'checks': None, 'errors': None, 'loss_per_mille': None,
                    'supplementary': entry['reason']}
    return {'candidate': False, 'qualified': False, 'score': None,
            'checks': None, 'errors': None, 'loss_per_mille': None,
            'supplementary': None}
