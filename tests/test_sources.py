import copy
import hashlib
import httpx
import pytest
from astrbot_plugin_kouhu_judge.editorial_service import EditorialService,official_url
from astrbot_plugin_kouhu_judge.providers.common import Fetcher,FetchError,text
from astrbot_plugin_kouhu_judge.providers.codeforces import CodeforcesProvider
from astrbot_plugin_kouhu_judge.providers.atcoder import AtCoderProvider
from astrbot_plugin_kouhu_judge.difficulty import atcoder_to_cf


class StubFetcher:
    def __init__(self,data):self.data=data;self.calls=[]
    async def get(self,url,json_data=False):self.calls.append(url);return self.data[url]


def test_official_host_allowlist():
    assert official_url('cf','https://codeforces.com/blog/entry/1')
    assert official_url('at','https://atcoder.jp/contests/abc357/editorial/10193')
    for url in ['https://evil.com/a','https://codeforces.com.evil.com/blog/entry/1','http://codeforces.com/blog/entry/1','https://x@codeforces.com/blog/entry/1']:
        assert not official_url('cf',url)


async def test_atcoder_missing_difficulty(config):
    f=StubFetcher({'https://kenkoooo.com/atcoder/resources/problems.json':[{'id':'a','contest_id':'c'},{'id':'b','contest_id':'c'}],
      'https://kenkoooo.com/atcoder/resources/problem-models.json':{'b':{'difficulty':1000}}})
    rows=await AtCoderProvider(f,None,config).metadata()
    assert len(rows)==1 and rows[0]['id']=='b' and rows[0]['rating']==1400
    assert atcoder_to_cf(None,config) is None


async def test_cf_api_failure():
    f=StubFetcher({'https://codeforces.com/api/problemset.problems':{'status':'FAILED'}})
    with pytest.raises(FetchError):await CodeforcesProvider(f,None).metadata()


async def test_network_failure():
    def handler(request):return httpx.Response(503)
    f=Fetcher(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        with pytest.raises(FetchError):await f.get('https://codeforces.com/api/problemset.problems',True)
    finally:await f.close()


async def test_no_editorial():
    f=StubFetcher({'https://atcoder.jp/contests/c/editorial':'<h3>Task</h3><p>No editorial yet</p>'})
    with pytest.raises(FetchError):await EditorialService(f).fetch('at','https://atcoder.jp/contests/c/editorial','c_a')


async def test_official_at_task_link_and_body():
    url='https://atcoder.jp/contests/c/editorial';detail=url+'/123'
    html='<h3>D <a href="/contests/c/tasks/c_d"></a></h3><div class="editorial-section"><ul><li><span>Official</span><a href="'+detail+'">Editorial</a></li></ul></div>'
    body='Trusted official body. '*10
    f=StubFetcher({url:html,detail:'<div id="main-container"><div class="col-sm-12"><h2>Editorial</h2><hr><div><p>'+body+'</p></div></div></div>'})
    content,result,v=await EditorialService(f).fetch('at',url,'c_d')
    assert result==detail and v['method']=='official-directory' and 'Trusted official body.' in content
    with pytest.raises(FetchError):await EditorialService(f).fetch('at',url,'c_e')


async def test_empty_editorial_rejected():
    directory='https://codeforces.com/contest/1';detail='https://codeforces.com/blog/entry/2'
    f=StubFetcher({directory:f'<a href="{detail}">Tutorial</a>',detail:'<div class="ttypography"> </div>'})
    with pytest.raises(FetchError):await EditorialService(f).fetch('cf',directory,'A')


def test_pre_spaces_and_cf_lines():
    assert text('<pre>  a  b\n c\n</pre>')=='  a  b\n c\n'
    assert text('<pre><div>1 2</div><div>3 4</div></pre>')=='1 2\n3 4'


def test_reviewed_bank_rejects_tampering(problem):
    problem.verified = False
    problem.verification = {
        'method': 'maintainer-reviewed',
        'reviewer': 'Test reviewer',
        'checked_at': '2000-01-01',
        'source': 'Synthetic official editorial association',
        'sha256': hashlib.sha256(problem.official_editorial.encode()).hexdigest(),
    }
    assert EditorialService.validate_local(problem).verified
    tampered = copy.deepcopy(problem)
    tampered.official_editorial += 'tampered'
    with pytest.raises(ValueError):
        EditorialService.validate_local(tampered)


async def test_import_validation_atomic(setup_game,tmp_path,problem):
    g,db,m,a,b=setup_game
    path=tmp_path/'invalid.json';path.write_text('['+problem.dump()+']',encoding='utf-8')
    with pytest.raises(ValueError):await g.problems.import_json(path)
    assert await db.run(lambda c:c.execute('SELECT COUNT(*) FROM problems').fetchone()[0])==1


async def test_cf_official_keeps_pre_blocks_and_sample_whitespace():
    url='https://codeforces.com/problemset/problem/1/A'
    html="""<div class="problem-statement"><p>Use the following pseudocode:</p>
    <pre>`x = 0<br>    if x &lt; 1<br>        x += 1<br>`</pre>
    <div class="input-specification"><p>Read x.</p></div>
    <div class="output-specification"><p>Print x.</p></div>
    <div class="sample-test"><div class="input"><pre>  0
</pre></div><div class="output"><pre>1
</pre></div></div></div>"""

    class Editorials:
        async def fetch(self,*args):
            return 'Editorial','https://codeforces.com/blog/entry/1',{}

    provider=CodeforcesProvider(StubFetcher({url:html}),Editorials())
    p=await provider.fetch_problem({'contestId':1,'index':'A','name':'Test','rating':1200})
    assert '```\nx = 0\n    if x < 1\n        x += 1\n```' in p.public()['statement']
    assert (p.samples[0].input,p.samples[0].output)==('  0\n','1\n')


def test_missing_pseudocode_is_rejected_except_reviewed_repair(problem):
    from astrbot_plugin_kouhu_judge.models import RenderContentError
    from astrbot_plugin_kouhu_judge.statement_quality import CF1373C_CODE,CF1373C_INTRO
    problem.statement=CF1373C_INTRO+'\n\nNote that the $$$inf$$$ denotes infinity.'
    with pytest.raises(RenderContentError,match='伪代码疑似缺失'):
        problem.public()

    problem.problem_id='cf:1373C'
    assert problem.public()['statement'].count(CF1373C_CODE)==1
    assert CF1373C_CODE not in problem.statement
    problem.statement=problem.public()['statement']
    assert problem.public()['statement'].count(CF1373C_CODE)==1
