import asyncio
import copy
import math
import pytest
from test_entry import plugin
from astrbot_plugin_kouhu_judge.challenge import policy,abandonment_penalty,difficulty_units
from astrbot_plugin_kouhu_judge.commands import parse
from astrbot_plugin_kouhu_judge.database import Database
from astrbot_plugin_kouhu_judge.models import GameError,Identity,Judgment


@pytest.fixture
def clock(monkeypatch):
    now=[1_000_000.0]
    monkeypatch.setattr('astrbot_plugin_kouhu_judge.database.time.time',lambda:now[0])
    return now


async def rating(db,who,value):
    await db.touch(who,'chat')
    await db.run(lambda c:c.execute('UPDATE users SET rating=? WHERE platform_id=? AND user_id=?',(value,who.platform_id,who.user_id)),True)


async def balance(db,who):
    return await db.run(lambda c:c.execute('SELECT rating FROM users WHERE platform_id=? AND user_id=?',(who.platform_id,who.user_id)).fetchone()[0])


async def open_challenge(setup_game,clock,who=None,base=1200):
    game,db,mock,a,b=setup_game
    who=who or a
    await rating(db,who,base)
    response=await game.execute(who,parse('/new cf 2200-2200'))
    current=await db.current(who.room_id)
    return response,current,await db.challenge(current['round_id'])


def test_exponential_policy_bounds_and_shape():
    assert policy(1000,1000) is None and policy(1000,990) is None
    assert difficulty_units(1000)==1000 and difficulty_units(2000)==10000
    durations=[policy(1000,1000+gap)[0] for gap in range(1,5001)]
    penalties=[policy(1000,1000+gap)[1] for gap in range(1,5001)]
    assert max(durations)<=21600 and min(durations)==900
    assert durations==sorted(durations,reverse=True)
    assert penalties==sorted(penalties,reverse=True)
    assert policy(1000,1100)[0]-policy(1000,1200)[0]<policy(1000,1700)[0]-policy(1000,1800)[0]
    lower=policy(1000,2500)
    higher=policy(2000,3500)
    assert lower[0]>higher[0]==900
    assert lower[1]>higher[1]==5


@pytest.mark.parametrize('fraction,expected',[(0,0),(.1,0),(.3,0),(.3001,7),(.4,8),(.5,10),(.999,20),(1,20),(2,20)])
def test_giveup_grace_and_ceil(fraction,expected):
    assert abandonment_penalty(20,fraction*10000,10000)==expected


@pytest.mark.parametrize('text,own_rating,expected',[
    ('/new',1200,False),('/new cf',1200,False),
    ('/new cf 2200-2200',2200,False),('/new cf 2200-2200',2300,False),
    ('/new cf 2200',2000,True),('/new 2200',2000,True),
    ('/new cf 1200-3000',2000,True),
])
async def test_only_explicit_actual_higher_draws(setup_game,clock,text,own_rating,expected):
    game,db,mock,a,b=setup_game
    await rating(db,a,own_rating)
    reply=await game.execute(a,parse(text))
    current=await db.current(a.room_id);challenge=await db.challenge(current['round_id'])
    assert bool(challenge)==expected
    assert ('限时挑战' in reply.text)==expected
    if expected:
        assert challenge['rating_at_open']==own_rating and challenge['difficulty']==2200
        assert challenge['deadline']==clock[0]+challenge['time_limit']
        assert challenge['user_id']==a.user_id
        assert challenge['policy_version']=='explicit-challenge-v2'
        assert '截止' in reply.text and '无人 AC' not in reply.text and '30%' not in reply.text


async def test_challenge_rules_only_in_extended_help(setup_game,clock):
    game,db,mock,a,b=setup_game
    await open_challenge(setup_game,clock)
    basic=await game.execute(a,parse('/help',generic=True))
    assert 'help all' in basic.text and '前30%' not in basic.text and 'recalculate' not in basic.text
    for text in ['/help all','/kh HELP ALL','help all']:
        full=await game.execute(a,parse(text,bare=True))
        assert '前30%' in full.text and '难度单位' in full.text and '任何人' in full.text
    for command in ['/cur','/cue']:
        game.original_renderer=game.renderer
        result=await game.execute(a,parse(command))
        assert '截止' in result.text and '30%' not in result.text and '无人 AC' not in result.text


async def test_low_draw_from_high_range_unaffected(setup_game,clock):
    game,db,mock,a,b=setup_game;await rating(db,a,2300)
    await game.execute(a,parse('/new cf 2000-3000'))
    assert await db.challenge((await db.current(a.room_id))['round_id']) is None


async def test_timer_starts_after_render_and_committed_rating(setup_game,clock):
    game,db,mock,a,b=setup_game;await rating(db,a,1500)
    original=game.renderer.render
    async def render(*args,**kw):
        clock[0]+=600
        await rating(db,a,1700)
        return await original(*args,**kw)
    game.renderer.render=render
    await game.execute(a,parse('/new cf 2200-2200'))
    challenge=await db.challenge((await db.current(a.room_id))['round_id'])
    assert challenge['rating_at_open']==1700
    assert challenge['deadline']==clock[0]+policy(1700,2200)[0]


async def test_timeout_atomic_once_and_opener_only(setup_game,clock):
    game,db,mock,a,b=setup_game
    reply,current,ch=await open_challenge(setup_game,clock)
    await rating(db,b,1700)
    clock[0]=ch['deadline']
    other=Database(db.path,game.c)
    results=await asyncio.gather(db.expire_challenges(),other.expire_challenges())
    assert sum(len(x) for x in results)==1
    assert await balance(db,a)==1200-ch['penalty']
    assert await balance(db,b)==1700
    assert await db.current(a.room_id) is None
    assert (await db.challenge(current['round_id']))['charged']==ch['penalty']
    assert await db.expire_challenges()==[]
    with pytest.raises(GameError,match='超时'):await game.execute(a,parse('/cur'))
    assert not mock.calls


@pytest.mark.parametrize('fraction',[.1,.3,.31,.4,.5,.99])
async def test_giveup_fraction_charges_opener_not_caller(setup_game,clock,fraction):
    game,db,mock,a,b=setup_game
    reply,current,ch=await open_challenge(setup_game,clock)
    clock[0]+=ch['time_limit']*fraction
    reply=await game.execute(b,parse('/giveup'))
    charge=0 if fraction<=.3 else math.ceil(ch['penalty']*fraction)
    assert await balance(db,a)==1200-charge
    assert await balance(db,b)==1200
    assert f'-{charge}' in reply.text
    assert (await db.challenge(current['round_id']))['charged']==charge
    assert not await db.expire_challenges()


async def test_any_ac_cancels_penalty_not_reopened_by_giveup(setup_game,clock):
    game,db,mock,a,b=setup_game
    _,current,ch=await open_challenge(setup_game,clock)
    result=await game.execute(b,parse('/submit sum each a_i in O(n)'),'other-ac')
    assert result.text.startswith('AC')
    assert (await db.challenge(current['round_id']))['state']=='succeeded'
    clock[0]=ch['deadline']+100
    assert await db.expire_challenges()==[]
    await game.execute(a,parse('/giveup'))
    assert await balance(db,a)==1200


async def test_wa_and_uncertain_do_not_cancel(setup_game,clock):
    game,db,mock,a,b=setup_game
    _,current,ch=await open_challenge(setup_game,clock)
    await game.execute(b,parse('/submit guess'),'wa')
    mock.error=True
    await game.execute(a,parse('/submit guess'),'uncertain')
    clock[0]=ch['deadline']
    await db.expire_challenges()
    assert await balance(db,a)==1200-ch['penalty']


async def test_judge_running_ac_after_deadline_is_stale(setup_game,clock):
    game,db,mock,a,b=setup_game
    _,current,ch=await open_challenge(setup_game,clock)
    mock.block=True
    pending=asyncio.create_task(game.execute(b,parse('/submit sum each a_i in O(n)'),'pending'))
    await mock.entered.wait()
    clock[0]=ch['deadline']
    mock.release.set()
    result=await pending
    assert result.text.startswith('STALE')
    assert await balance(db,a)==1200-ch['penalty']
    assert await db.run(lambda c:c.execute('SELECT COUNT(*) FROM solves').fetchone()[0])==0


async def test_reserve_boundary_blocks_model(setup_game,clock):
    game,db,mock,a,b=setup_game
    _,current,ch=await open_challenge(setup_game,clock)
    clock[0]=ch['deadline']
    with pytest.raises(GameError,match='超时'):await db.reserve(a,current,'late','solution')
    assert not mock.calls


async def test_restart_expires_and_preserves_existing_plain_rounds(setup_game,clock):
    game,db,mock,a,b=setup_game
    _,current,ch=await open_challenge(setup_game,clock)
    who=Identity('qq','private-user')
    await db.touch(who,'new');await db.start_round(who,'cf:MOCK')
    plain=await db.current(who.room_id)
    clock[0]=ch['deadline']+100
    reopened=Database(db.path,game.c);await reopened.initialize()
    await reopened.expire_challenges()
    assert await reopened.current(a.room_id) is None
    assert await reopened.current(who.room_id)==plain
    assert await balance(reopened,a)==1200-ch['penalty']
    await reopened.expire_challenges()
    assert await balance(reopened,a)==1200-ch['penalty']


async def test_default_new_after_timeout_and_late_does_not_refund(setup_game,clock):
    game,db,mock,a,b=setup_game;game.c.dedup='none'
    _,current,ch=await open_challenge(setup_game,clock)
    clock[0]=ch['deadline']
    await game.execute(a,parse('/new'))
    next_round=await db.current(a.room_id)
    assert await db.challenge(next_round['round_id']) is None
    result=await game.execute(a,parse('/late cf:MOCK sum each a_i in O(n)'),'late-ac')
    # Explicit synthetic problem IDs are not parsed as CF IDs; use the current command object.
    assert result.text.startswith('补交 AC')
    assert await balance(db,a)==1200-ch['penalty']


async def test_recalculate_keeps_penalties_and_later_ac(setup_game,clock,problem):
    game,db,mock,a,b=setup_game
    _,current,ch=await open_challenge(setup_game,clock)
    clock[0]=ch['deadline'];await db.expire_challenges()
    clock[0]+=10
    await game.execute(a,parse('/new'))
    await game.execute(a,parse('/submit sum each a_i in O(n)'),'ac-after-loss')
    expected=await balance(db,a)
    await db.recalculate(game.rating)
    assert await balance(db,a)==expected
    await db.recalculate(game.rating)
    assert await balance(db,a)==expected


async def test_migration_v5_keeps_rounds_no_retroactive_challenge(setup_game,clock):
    game,db,mock,a,b=setup_game
    await game.execute(a,parse('/new'))
    before=await db.current(a.room_id)
    await db.run(lambda c:c.executescript('DROP TABLE round_challenges; PRAGMA user_version=5;'))
    restored=Database(db.path,game.c);await restored.initialize()
    assert await restored.current(a.room_id)==before
    assert await restored.challenge(before['round_id']) is None
    assert await restored.run(lambda c:c.execute('PRAGMA user_version').fetchone()[0])==6


async def test_giveup_balance_cannot_go_negative(setup_game,clock):
    game,db,mock,a,b=setup_game
    _,current,ch=await open_challenge(setup_game,clock,base=1)
    clock[0]=ch['deadline'];await db.expire_challenges()
    assert await balance(db,a)==0
    assert (await db.challenge(current['round_id']))['charged']==1


async def test_background_worker_settles_without_message(plugin,problem,clock):
    p,At,mock=plugin
    await p.initialize();await p.db.add_problem(problem)
    who=Identity('qq','A','123')
    await p.db.touch(who,'new')
    await p.db.start_round(who,problem.problem_id,explicit_difficulty=True)
    current=await p.db.current(who.room_id);ch=await p.db.challenge(current['round_id'])
    clock[0]=ch['deadline']
    # A single sweep is the first action in the real periodic worker.
    p.challenge_task.cancel();await asyncio.gather(p.challenge_task,return_exceptions=True)
    worker=asyncio.create_task(p.watch_challenges())
    try:
        for _ in range(100):
            if (await p.db.challenge(current['round_id']))['state']=='failed':break
            await asyncio.sleep(.001)
        assert await p.db.current(who.room_id) is None
        assert await balance(p.db,who)==1200-ch['penalty']
    finally:
        worker.cancel();await asyncio.gather(worker,return_exceptions=True)
        async def close():pass
        p.renderer.close=close
        await p.terminate()
        assert p.challenge_task is None
