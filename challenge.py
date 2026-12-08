"""Explicit above-rating draws: durable, versioned challenge policy."""
import math
from datetime import datetime,timezone,timedelta

POLICY_VERSION='explicit-challenge-v2'
TIME_SCALE=100_000
PENALTY_SCALE=32_500


def difficulty_units(rating):
    return 10 ** (2 + rating / 1000)


def policy(opener_rating, problem_rating):
    """Apply both curves to the absolute gap after converting each rating."""
    if problem_rating <= opener_rating:
        return None
    unit_gap = difficulty_units(problem_rating) - difficulty_units(opener_rating)
    if unit_gap >= TIME_SCALE:
        seconds = 900
    else:
        seconds = round(21600 * math.exp(-math.log(24) * (unit_gap / TIME_SCALE) ** 2))
    penalty = max(5, math.ceil(60 * math.exp(-unit_gap / PENALTY_SCALE)))
    return seconds,penalty


def abandonment_penalty(full_penalty,elapsed,time_limit):
    fraction=max(0,min(1,elapsed/time_limit))
    if elapsed<=time_limit*0.3+1e-6:return 0
    return math.ceil(full_penalty*fraction)


def format_duration(seconds):
    minutes=max(0,math.ceil(seconds/60))
    hours,minutes=divmod(minutes,60)
    return (f'{hours}小时' if hours else '')+(f'{minutes}分钟' if minutes or not hours else '')


def challenge_notice(row,now):
    if not row or row['state']!='active':return ''
    deadline=datetime.fromtimestamp(row['deadline'],timezone(timedelta(hours=8))).strftime('%m-%d %H:%M:%S')
    return (f"\n限时挑战 · 开题者 {row['user_id']}\n限时 {format_duration(row['time_limit'])}，剩余 {format_duration(row['deadline']-now)}；"
            f"截止 {deadline}（北京时间）。")
