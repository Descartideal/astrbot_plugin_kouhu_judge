import copy
import pytest
from test_entry import plugin
from astrbot_plugin_kouhu_judge.commands import parse
from astrbot_plugin_kouhu_judge.database import Database
from astrbot_plugin_kouhu_judge.models import GameError, Identity, Judgment
from astrbot_plugin_kouhu_judge.rating import RatingStrategy


@pytest.mark.parametrize('text',[
    'log','/log',' LOG ','/LoG','/kh log','kh log',
    'log 2','/log 2','/KH LOG 2 [MSG_ID:test]',
])
def test_log_parser(text):
    cmd=parse(text,bare=True)
    assert cmd.name=='log'
    assert cmd.argument==('2' if '2' in text else '')


@pytest.mark.parametrize('text',['log 0','log -1','/log 1.5','log A','log 2 3','log 1000000000'])
def test_log_invalid_page(text):
    with pytest.raises(GameError,match='页码'):parse(text,bare=True)


def test_log_does_not_capture_unrelated_text():
    assert parse('log') is None
    assert parse('/logger') is None
    assert parse('please log my AC',bare=True) is None


@pytest.mark.parametrize('text',['log all','/log all','/KH LOG ALL','log AlL [MSG_ID:123]'])
def test_log_all_parser(text):
    cmd=parse(text,bare=True)
    assert (cmd.name,cmd.argument)==('log','all')


@pytest.mark.parametrize('text',['log all 2','log alligator','log 2 all'])
def test_log_all_invalid_argument(text):
    with pytest.raises(GameError,match='页码'):parse(text,bare=True)


async def accept(db,who,problem,*,verdict='AC',late=False):
    await db.touch(who,'submit')
    await db.add_problem(problem)
    await db.start_round(who,problem.problem_id)
    target=await db.current(who.room_id)
    mid=str(target['round_id'])
    if late:
        await db.giveup(who.room_id)
        target=await db.late_target(who,problem.problem_id)
        sid=await db.reserve_late(who,target,mid,'private solution')
        await db.finish_late(who,target,sid,Judgment(verdict=verdict),'mock')
    else:
        sub,_=await db.reserve(who,target,mid,'private solution')
        await db.finish(who,target,sub['submission_id'],Judgment(verdict=verdict),'mock',RatingStrategy(db.config))
        await db.giveup(who.room_id)


async def test_log_collects_only_owner_ac_across_rooms(setup_game,problem):
    g,db,m,a,b=setup_game
    await accept(db,a,problem)
    other_group=Identity(a.platform_id,a.user_id,'another-group')
    private=Identity(a.platform_id,a.user_id)
    duplicate=copy.deepcopy(problem);duplicate.title='Latest accepted snapshot'
    await accept(db,other_group,duplicate)
    p=copy.deepcopy(problem);p.problem_id='at:abc999_a';p.platform='at';p.title='Practice late'
    await accept(db,private,p,late=True)
    hidden=copy.deepcopy(problem);hidden.problem_id='cf:OTHER_USER';hidden.title='Other user secret'
    await accept(db,b,hidden)
    hidden.problem_id='cf:OTHER_PLATFORM';hidden.title='Other platform secret'
    await accept(db,Identity('other-platform',a.user_id),hidden)
    total,rows=await db.accepted_log(a)
    assert total==2
    assert [r['problem_id'] for r in rows]==['at:abc999_a',problem.problem_id]
    assert rows[1]['title']=='Latest accepted snapshot'
    assert all(set(row)=={'problem_id','accepted_at','title','difficulty'} for row in rows)
    response=await g.execute(a,parse('log',bare=True))
    assert '共 2 题' in response.text and 'Other' not in response.text
    assert 'private solution' not in response.text and not m.calls
    all_result=await g.execute(a,parse('log all',bare=True))
    assert '共 2 题' in all_result.text and 'Other' not in all_result.text


async def test_log_includes_unrecorded_practice_and_late(setup_game,problem):
    g,db,m,a,b=setup_game;g.c.record_practice=False
    await db.touch(a,'new');await db.touch(b,'submit')
    await db.start_round(a,problem.problem_id)
    current=await db.current(a.room_id)
    for who in [b,a]:
        sub,_=await db.reserve(who,current,who.user_id,'solution')
        await db.finish(who,current,sub['submission_id'],Judgment(verdict='AC'),'mock',RatingStrategy(g.c))
    assert await db.run(lambda c:c.execute('SELECT COUNT(*) FROM solves WHERE user_id=?',(a.user_id,)).fetchone()[0])==0
    p=copy.deepcopy(problem);p.problem_id='cf:LATE'
    await accept(db,Identity(a.platform_id,a.user_id),p,late=True)
    total,rows=await db.accepted_log(a)
    assert total==2 and {r['problem_id'] for r in rows}=={problem.problem_id,'cf:LATE'}


@pytest.mark.parametrize('verdict',['WA','UNCERTAIN','PENDING','STALE'])
async def test_log_excludes_non_ac(setup_game,problem,verdict):
    g,db,m,a,b=setup_game
    await accept(db,a,problem,verdict=verdict)
    assert await db.accepted_log(a)==(0,[])


async def test_log_legacy_solve_without_submission(setup_game,problem):
    g,db,m,a,b=setup_game
    await accept(db,a,problem)
    await db.run(lambda c:c.execute('DELETE FROM submissions'),True)
    total,rows=await db.accepted_log(a)
    assert total==1 and rows[0]['problem_id']==problem.problem_id


async def test_log_pagination_and_read_only(setup_game,problem):
    g,db,m,a,b=setup_game
    for i in range(23):
        p=copy.deepcopy(problem);p.problem_id=f'cf:PAGE{i:02}';p.title=f'题目 {i}'
        await accept(db,a,p)
    before=await db.run(lambda c:list(c.iterdump()))
    first=await g.execute(a,parse('log',bare=True))
    second=await g.execute(a,parse('/log 2'))
    assert '共 23 题' in first.text and '第 1/2 页' in first.text and '下一页：log 2' in first.text
    assert sum(' · 难度 ' in line for line in first.text.splitlines())==20
    assert '第 2/2 页' in second.text and '21.' in second.text and '23.' in second.text
    assert sum(' · 难度 ' in line for line in second.text.splitlines())==3
    assert '下一页' not in second.text
    with pytest.raises(GameError,match='共 2 页'):await g.execute(a,parse('log 3',bare=True))
    after=await db.run(lambda c:list(c.iterdump()))
    assert before==after and not m.calls and g.renderer.calls==0
    restored=Database(db.path,g.c)
    assert (await restored.accepted_log(a,2))[0]==23


async def test_log_empty_no_registration_or_current_change(setup_game,problem):
    g,db,m,a,b=setup_game
    before=await db.run(lambda c:list(c.iterdump()))
    assert '还没有 AC' in (await g.execute(a,parse('/log'))).text
    assert '还没有 AC' in (await g.execute(a,parse('/log all'))).text
    assert before==await db.run(lambda c:list(c.iterdump()))
    await db.touch(a,'new');await db.start_round(a,problem.problem_id)
    current=await db.current(a.room_id)
    await g.execute(a,parse('/log'))
    assert current==await db.current(a.room_id)


async def test_log_all_includes_every_page_read_only(setup_game,problem):
    g,db,m,a,b=setup_game
    for i in range(45):
        p=copy.deepcopy(problem);p.problem_id=f'cf:ALL{i:02}'
        await accept(db,a,p)
    before=await db.run(lambda c:list(c.iterdump()))
    result=await g.execute(a,parse('/log all'))
    assert '共 45 题 · 全部 3 页' in result.text
    assert all(f'第 {page}/3 页' in result.text for page in [1,2,3])
    assert sum(' · 难度 ' in line for line in result.text.splitlines())==45
    assert '45. cf:ALL00' in result.text and '1. cf:ALL44' in result.text
    assert '下一页' not in result.text
    total,rows=await db.accepted_log(a,page_size=None)
    assert total==len(rows)==45
    assert before==await db.run(lambda c:list(c.iterdump()))
    assert not m.calls and g.renderer.calls==0


async def test_log_forbidden_group_has_no_output(setup_game):
    g,db,m,a,b=setup_game
    response=await g.execute(Identity(a.platform_id,a.user_id,'not-enabled'),parse('/log'))
    assert not response.text and not response.images


async def test_log_entry_after_wake_prefix_stripped(plugin,problem):
    from test_entry import Event
    p,At,m=plugin
    await p.initialize()
    who=Identity('qq','A','123','Player A')
    await accept(p.db,who,problem)
    event=Event('log')
    event.message_obj.message_str='/log'
    assert p.accepts_event(event)
    await p.route(event)
    assert event.stopped and not event.llm
    assert len(event.sent)==1 and event.sent[0][0]=='chain'
    assert len(event.sent[0][1])==1
    forward=event.sent[0][1][0]
    assert len(forward.nodes)==1
    assert 'cf:MOCK' in forward.nodes[0].content[0][1]
    assert all(node.uin=='BOT' and node.name=='口胡判题 · AC 记录' for node in forward.nodes)
    assert not m.calls
    await p.fetcher.close()


async def test_log_full_page_is_one_forward_card(plugin,problem):
    from test_entry import Event
    p,At,m=plugin;await p.initialize()
    who=Identity('qq','A','123','Player A')
    for i in range(21):
        item=copy.deepcopy(problem);item.problem_id=f'cf:FORWARD{i}'
        await accept(p.db,who,item)
    event=Event('/log');await p.route(event)
    assert len(event.sent)==1 and event.sent[0][0]=='chain'
    forward=event.sent[0][1][0]
    assert len(forward.nodes)==1  # The entire page is ONE message inside ONE forward card.
    content=forward.nodes[0].content[0][1]
    assert '下一页：log 2' in content
    assert sum(' · 难度 ' in line for line in content.splitlines())==20
    page2=Event('log 2');await p.route(page2)
    assert len(page2.sent)==1 and len(page2.sent[0][1][0].nodes)==1
    assert '第 2/2 页' in page2.sent[0][1][0].nodes[0].content[0][1]
    all_event=Event('/log all');await p.route(all_event)
    assert len(all_event.sent)==1 and all_event.sent[0][0]=='chain'
    assert len(all_event.sent[0][1])==len(all_event.sent[0][1][0].nodes)==1
    all_text=all_event.sent[0][1][0].nodes[0].content[0][1]
    assert '全部 2 页' in all_text and '第 1/2 页' in all_text and '第 2/2 页' in all_text
    assert sum(' · 难度 ' in line for line in all_text.splitlines())==21
    empty=Event('/log',uid='no-history');await p.route(empty)
    assert empty.sent[0][0]=='text' and '还没有 AC' in empty.sent[0][1]
    assert not m.calls
    await p.fetcher.close()
