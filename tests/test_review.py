import json
from dataclasses import asdict
import pytest
from astrbot_plugin_kouhu_judge.commands import parse
from astrbot_plugin_kouhu_judge.judge_service import JudgeService
from astrbot_plugin_kouhu_judge.models import Judgment, GameError

@pytest.mark.parametrize('rating,effort', [(1799,None),(1800,'low'),(2199,'low'),(2200,'medium')])
async def test_difficulty_effort(config,problem,rating,effort):
    config.api_key='test'
    config.judge_two_stage=False
    problem.normalized_rating=rating
    class Model:
        async def call(self,*args,**kwargs):
            assert kwargs.get('reasoning_effort')==effort
            return asdict(Judgment('WA',.9,logical_errors=[]))
    result=await JudgeService(Model(),config).judge(problem,'some idea',[])
    assert result.verdict=='UNCERTAIN'

async def test_appeal_after_round_and_duplicate(setup_game):
    game,db,m,a,b=setup_game
    await game.execute(a,parse('/new'))
    await game.execute(a,parse('/submit guess'),'first')
    await game.execute(a,parse('/giveup'))
    cmd=parse('/申诉 只走新点')
    with pytest.raises(GameError):
        await game.execute(b,cmd,'other')
    first=await game.execute(a,cmd,'appeal')
    assert first.text==(await game.execute(a,cmd,'appeal')).text
    rows=await db.run(lambda c:list(c.execute('SELECT reason,transcript,problem_snapshot FROM judgment_appeals')))
    assert len(rows)==1 and rows[0][0]=='只走新点'
    turn,=json.loads(rows[0][1])
    assert (turn['content'],turn['verdict'])==('guess','WA')
    assert turn['feedback'] and json.loads(rows[0][2])['problem_id']=='cf:MOCK'
