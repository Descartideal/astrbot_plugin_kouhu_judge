"""SQLite WAL。写入用 BEGIN IMMEDIATE，所有 I/O 在工作线程内串行执行。"""
import asyncio
import json
import sqlite3
import time
from pathlib import Path
from .models import Problem, GameError
from .challenge import policy as challenge_policy,abandonment_penalty,POLICY_VERSION

SCHEMA = '''
CREATE TABLE IF NOT EXISTS users(
 platform_id TEXT NOT NULL,user_id TEXT NOT NULL,display_name TEXT NOT NULL,
 rating INTEGER NOT NULL DEFAULT 1200,scored_solve_count INTEGER NOT NULL DEFAULT 0,
 rating_version TEXT NOT NULL,created_at REAL NOT NULL,PRIMARY KEY(platform_id,user_id));
CREATE TABLE IF NOT EXISTS problems(
 problem_id TEXT PRIMARY KEY,platform TEXT NOT NULL,title TEXT NOT NULL,
 original_rating REAL NOT NULL,normalized_rating INTEGER NOT NULL,statement TEXT NOT NULL,
 official_editorial TEXT NOT NULL,editorial_url TEXT NOT NULL,cache_status TEXT NOT NULL,
 updated_at REAL NOT NULL,payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rooms(
 room_id TEXT PRIMARY KEY,room_type TEXT NOT NULL,platform_id TEXT NOT NULL,
 current_problem_id TEXT REFERENCES problems(problem_id),current_generation INTEGER NOT NULL DEFAULT 0,updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS room_rounds(
 round_id INTEGER PRIMARY KEY AUTOINCREMENT,room_id TEXT NOT NULL REFERENCES rooms(room_id),
 problem_id TEXT NOT NULL REFERENCES problems(problem_id),generation INTEGER NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('active','solved','given_up','closed')),
 first_blood_user_id TEXT,started_at REAL NOT NULL,finished_at REAL,problem_snapshot TEXT NOT NULL,UNIQUE(room_id,generation));
CREATE TABLE IF NOT EXISTS submissions(
 submission_id INTEGER PRIMARY KEY AUTOINCREMENT,round_id INTEGER NOT NULL REFERENCES room_rounds(round_id),
 room_id TEXT NOT NULL REFERENCES rooms(room_id),platform_id TEXT NOT NULL,user_id TEXT NOT NULL,
 message_id TEXT NOT NULL,content TEXT NOT NULL,verdict TEXT NOT NULL DEFAULT 'PENDING',
 feedback TEXT NOT NULL DEFAULT '',judge_model TEXT NOT NULL DEFAULT '',submitted_at REAL NOT NULL,
 FOREIGN KEY(platform_id,user_id) REFERENCES users(platform_id,user_id),UNIQUE(room_id,message_id));
CREATE TABLE IF NOT EXISTS solves(
 solve_id INTEGER PRIMARY KEY AUTOINCREMENT,platform_id TEXT NOT NULL,user_id TEXT NOT NULL,
 problem_id TEXT NOT NULL REFERENCES problems(problem_id),room_id TEXT NOT NULL REFERENCES rooms(room_id),
 round_id INTEGER NOT NULL REFERENCES room_rounds(round_id),scored INTEGER NOT NULL,
 rating_before INTEGER NOT NULL,rating_after INTEGER NOT NULL,difficulty INTEGER NOT NULL,
 rating_version TEXT NOT NULL,created_at REAL NOT NULL,
 FOREIGN KEY(platform_id,user_id) REFERENCES users(platform_id,user_id),UNIQUE(round_id,user_id));
CREATE UNIQUE INDEX IF NOT EXISTS one_scored_problem ON solves(platform_id,user_id,problem_id) WHERE scored=1;
CREATE UNIQUE INDEX IF NOT EXISTS one_first_blood ON solves(round_id) WHERE scored=1;
CREATE TABLE IF NOT EXISTS activity_events(
 room_id TEXT NOT NULL REFERENCES rooms(room_id),platform_id TEXT NOT NULL,user_id TEXT NOT NULL,command TEXT NOT NULL,timestamp REAL NOT NULL,
 FOREIGN KEY(platform_id,user_id) REFERENCES users(platform_id,user_id));
CREATE INDEX IF NOT EXISTS activity_recent ON activity_events(room_id,timestamp);
CREATE TABLE IF NOT EXISTS chat_sessions(
 room_id TEXT NOT NULL REFERENCES rooms(room_id),platform_id TEXT NOT NULL,user_id TEXT NOT NULL,messages TEXT NOT NULL,updated_at REAL NOT NULL,
 FOREIGN KEY(platform_id,user_id) REFERENCES users(platform_id,user_id),PRIMARY KEY(room_id,user_id));
CREATE TABLE IF NOT EXISTS room_members(
 room_id TEXT NOT NULL REFERENCES rooms(room_id),platform_id TEXT NOT NULL,user_id TEXT NOT NULL,display_name TEXT NOT NULL,
 FOREIGN KEY(platform_id,user_id) REFERENCES users(platform_id,user_id),PRIMARY KEY(room_id,user_id));
CREATE TABLE IF NOT EXISTS room_defaults(
 room_id TEXT PRIMARY KEY REFERENCES rooms(room_id),platform TEXT NOT NULL,low INTEGER NOT NULL,high INTEGER NOT NULL,updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sync_state(key TEXT PRIMARY KEY,value TEXT NOT NULL,updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS download_jobs(
 problem_id TEXT PRIMARY KEY,state TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,last_attempt REAL NOT NULL,
 next_retry REAL NOT NULL DEFAULT 0,error_kind TEXT NOT NULL DEFAULT '',source TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS late_submissions(
 late_id INTEGER PRIMARY KEY AUTOINCREMENT,round_id INTEGER NOT NULL REFERENCES room_rounds(round_id),
 room_id TEXT NOT NULL REFERENCES rooms(room_id),platform_id TEXT NOT NULL,user_id TEXT NOT NULL,
 message_id TEXT NOT NULL,content TEXT NOT NULL,verdict TEXT NOT NULL DEFAULT 'PENDING',
 feedback TEXT NOT NULL DEFAULT '',judge_model TEXT NOT NULL DEFAULT '',submitted_at REAL NOT NULL,
 FOREIGN KEY(platform_id,user_id) REFERENCES users(platform_id,user_id),UNIQUE(room_id,message_id));
CREATE INDEX IF NOT EXISTS late_history ON late_submissions(round_id,user_id,late_id);
CREATE TABLE IF NOT EXISTS judgment_appeals(
 appeal_id INTEGER PRIMARY KEY, room_id TEXT NOT NULL, user_id TEXT NOT NULL, message_id TEXT NOT NULL,
 round_id INTEGER NOT NULL REFERENCES room_rounds(round_id), reason TEXT NOT NULL,
 problem_snapshot TEXT NOT NULL, transcript TEXT NOT NULL, created_at REAL NOT NULL,
 UNIQUE(room_id,message_id));
CREATE TABLE IF NOT EXISTS prepared_problems(
 room_id TEXT PRIMARY KEY REFERENCES rooms(room_id),token TEXT NOT NULL,signature TEXT NOT NULL,
 problem_id TEXT NOT NULL REFERENCES problems(problem_id),snapshot TEXT NOT NULL,images TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS round_challenges(
 round_id INTEGER PRIMARY KEY REFERENCES room_rounds(round_id),
 platform_id TEXT NOT NULL,user_id TEXT NOT NULL,rating_at_open INTEGER NOT NULL,
 difficulty INTEGER NOT NULL,gap INTEGER NOT NULL,deadline REAL NOT NULL,
 time_limit INTEGER NOT NULL,penalty INTEGER NOT NULL,policy_version TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'active' CHECK(state IN ('active','succeeded','failed')),
 end_reason TEXT NOT NULL DEFAULT '',settled_at REAL,rating_before INTEGER,rating_after INTEGER,
 charged INTEGER NOT NULL DEFAULT 0,
 FOREIGN KEY(platform_id,user_id) REFERENCES users(platform_id,user_id));
CREATE INDEX IF NOT EXISTS challenge_deadlines ON round_challenges(state,deadline);
PRAGMA user_version=6;
'''


class Database:
    def __init__(self, path, config):
        self.path = Path(path); self.path.parent.mkdir(parents=True,exist_ok=True)
        self.config = config; self.lock = asyncio.Lock()

    def _connect(self):
        c = sqlite3.connect(self.path,timeout=30)
        c.row_factory=sqlite3.Row
        c.execute('PRAGMA foreign_keys=ON'); c.execute('PRAGMA busy_timeout=30000')
        return c

    async def run(self, fn, write=False):
        def work():
            c=self._connect()
            try:
                if write: c.execute('BEGIN IMMEDIATE')
                result=fn(c)
                c.commit()
                return result
            except BaseException:
                c.rollback(); raise
            finally:
                c.close()
        async with self.lock:
            return await asyncio.to_thread(work)

    async def initialize(self):
        def init(c):
            c.execute('PRAGMA journal_mode=WAL')
            version=c.execute('PRAGMA user_version').fetchone()[0]
            if version>6: raise RuntimeError('数据库来自更新版本，拒绝降级写入')
            if version==1:
                c.execute("ALTER TABLE room_rounds ADD COLUMN problem_snapshot TEXT NOT NULL DEFAULT ''")
                c.execute('UPDATE room_rounds SET problem_snapshot=(SELECT payload FROM problems p WHERE p.problem_id=room_rounds.problem_id)')
            c.executescript(SCHEMA)
            c.execute("UPDATE submissions SET verdict='UNCERTAIN', feedback='判题被重载中断，请用新消息重新提交。' WHERE verdict='PENDING'")
            c.execute("UPDATE late_submissions SET verdict='UNCERTAIN',feedback='补交判题被重载中断，请用新消息重新 late。' WHERE verdict='PENDING'")
        await self.run(init)

    async def touch(self, who, command):
        def op(c):
            now=time.time()
            c.execute('INSERT INTO users VALUES(?,?,?,1200,0,?,?) ON CONFLICT(platform_id,user_id) DO UPDATE SET display_name=excluded.display_name',
                      (who.platform_id,who.user_id,who.display_name,self.config.rating_version,now))
            c.execute('INSERT OR IGNORE INTO rooms VALUES(?,?,?,NULL,0,?)',(who.room_id,who.room_type,who.platform_id,now))
            c.execute('INSERT INTO room_members VALUES(?,?,?,?) ON CONFLICT(room_id,user_id) DO UPDATE SET display_name=excluded.display_name',
                      (who.room_id,who.platform_id,who.user_id,who.display_name))
            if command in {'new','cur','submit','giveup'}:
                c.execute('INSERT INTO activity_events VALUES(?,?,?,?,?)',(who.room_id,who.platform_id,who.user_id,command,now))
                c.execute('DELETE FROM activity_events WHERE timestamp<?',(now-7*86400,))
        await self.run(op,True)

    async def add_problem(self, p):
        await self.run(lambda c:c.execute('''INSERT INTO problems VALUES(?,?,?,?,?,?,?,?,?,?,?)
          ON CONFLICT(problem_id) DO UPDATE SET title=excluded.title,original_rating=excluded.original_rating,
          normalized_rating=excluded.normalized_rating,statement=excluded.statement,official_editorial=excluded.official_editorial,
          editorial_url=excluded.editorial_url,cache_status=excluded.cache_status,updated_at=excluded.updated_at,payload=excluded.payload''',
          (p.problem_id,p.platform,p.title,p.original_rating,p.normalized_rating,p.statement,p.official_editorial,p.editorial_url,
           'ready' if p.verified else 'unverified',p.updated_at,p.dump())),True)

    async def problem(self, problem_id):
        row=await self.run(lambda c:c.execute('SELECT payload FROM problems WHERE problem_id=?',(problem_id,)).fetchone())
        return Problem.load(row[0]) if row else None

    async def state(self,key,value=None):
        if value is None:
            row=await self.run(lambda c:c.execute('SELECT value FROM sync_state WHERE key=?',(key,)).fetchone())
            return json.loads(row[0]) if row else None
        await self.run(lambda c:c.execute('INSERT INTO sync_state VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at',(key,json.dumps(value),time.time())),True)

    async def download_ready(self,problem_id,source='official'):
        def op(c):
            if c.execute("SELECT 1 FROM problems WHERE problem_id=? AND cache_status IN ('ready','render_error')",(problem_id,)).fetchone():return False
            job=c.execute('SELECT next_retry,source FROM download_jobs WHERE problem_id=?',(problem_id,)).fetchone()
            return not job or job[1]!=source or job[0]<=time.time()
        return await self.run(op)

    async def record_download(self,problem_id,success,error_kind='',source=''):
        now=time.time();retry=0 if success else now+self.config.download_retry_hours*3600
        await self.run(lambda c:c.execute('''INSERT INTO download_jobs VALUES(?,?,1,?,?,?,?) ON CONFLICT(problem_id) DO UPDATE SET
          state=excluded.state,attempts=download_jobs.attempts+1,last_attempt=excluded.last_attempt,next_retry=excluded.next_retry,error_kind=excluded.error_kind,source=excluded.source''',
          (problem_id,'ready' if success else 'failed',now,retry,error_kind,source)),True)

    async def render_status(self,problem_id,ready):
        await self.run(lambda c:c.execute('UPDATE problems SET cache_status=? WHERE problem_id=?',('ready' if ready else 'render_error',problem_id)),True)

    async def set_default(self,who,platform,low,high):
        await self.run(lambda c:c.execute('INSERT INTO room_defaults VALUES(?,?,?,?,?) ON CONFLICT(room_id) DO UPDATE SET platform=excluded.platform,low=excluded.low,high=excluded.high,updated_at=excluded.updated_at',
                         (who.room_id,platform,low,high,time.time())),True)

    async def room_default(self,room_id):
        return await self.run(lambda c:_dict(c.execute('SELECT * FROM room_defaults WHERE room_id=?',(room_id,)).fetchone()))

    async def ensure_room(self,who):
        await self.run(lambda c:c.execute('INSERT OR IGNORE INTO rooms VALUES(?,?,?,NULL,0,?)',(who.room_id,who.room_type,who.platform_id,time.time())),True)

    async def prepared(self,room_id):
        return await self.run(lambda c:_dict(c.execute('SELECT * FROM prepared_problems WHERE room_id=?',(room_id,)).fetchone()))

    async def discard_prepared(self,room_id):
        await self.run(lambda c:c.execute('DELETE FROM prepared_problems WHERE room_id=?',(room_id,)),True)

    async def save_prepared(self,record):
        def op(c):
            latest=c.execute('SELECT problem_id FROM room_rounds WHERE room_id=? ORDER BY round_id DESC LIMIT 1',(record['room_id'],)).fetchone()
            if latest and latest[0]==record['problem_id']:return False
            c.execute('INSERT OR REPLACE INTO prepared_problems VALUES(?,?,?,?,?,?)',tuple(record[k] for k in ('room_id','token','signature','problem_id','snapshot','images')))
            return True
        return await self.run(op,True)

    async def current(self, room_id):
        return await self.run(lambda c: _dict(c.execute('''SELECT rr.* FROM room_rounds rr JOIN rooms r ON r.room_id=rr.room_id
          AND r.current_generation=rr.generation WHERE r.room_id=? AND r.current_problem_id IS NOT NULL''',(room_id,)).fetchone()))

    async def start_round(self, who, problem_id, prepared_token=None, *, explicit_difficulty=False):
        def op(c):
            now=time.time()
            self._expire_challenges(c,now,who.room_id)
            r=c.execute('SELECT * FROM rooms WHERE room_id=?',(who.room_id,)).fetchone()
            prev=c.execute('SELECT * FROM room_rounds WHERE room_id=? AND generation=?',(who.room_id,r['current_generation'])).fetchone()
            if prev and prev['status']=='active': raise GameError('已有活动题，请先完成或 giveup。使用cur可查看当前题目与样例')
            if prev and prev['status']=='solved': c.execute("UPDATE room_rounds SET status='closed' WHERE round_id=?",(prev['round_id'],))
            if prepared_token is not None:
                ready=c.execute('SELECT * FROM prepared_problems WHERE room_id=? AND token=? AND problem_id=?',(who.room_id,prepared_token,problem_id)).fetchone()
                if not ready:raise GameError('预备题已更新，请重试 new。')
            gen=r['current_generation']+1
            c.execute('UPDATE rooms SET current_problem_id=?,current_generation=?,updated_at=? WHERE room_id=?',(problem_id,gen,time.time(),who.room_id))
            snapshot=ready['snapshot'] if prepared_token is not None else c.execute('SELECT payload FROM problems WHERE problem_id=?',(problem_id,)).fetchone()[0]
            cursor=c.execute("INSERT INTO room_rounds(room_id,problem_id,generation,status,started_at,problem_snapshot) VALUES(?,?,?,'active',?,?)",(who.room_id,problem_id,gen,now,snapshot))
            if explicit_difficulty:
                rating=c.execute('SELECT rating FROM users WHERE platform_id=? AND user_id=?',(who.platform_id,who.user_id)).fetchone()[0]
                difficulty=Problem.load(snapshot).normalized_rating
                limits=challenge_policy(rating,difficulty)
                if limits:
                    seconds,penalty=limits
                    c.execute('''INSERT INTO round_challenges(round_id,platform_id,user_id,rating_at_open,difficulty,gap,deadline,time_limit,penalty,policy_version)
                      VALUES(?,?,?,?,?,?,?,?,?,?)''',(cursor.lastrowid,who.platform_id,who.user_id,rating,difficulty,difficulty-rating,now+seconds,seconds,penalty,POLICY_VERSION))
            if prepared_token is not None:c.execute('DELETE FROM prepared_problems WHERE room_id=? AND token=?',(who.room_id,prepared_token))
            return cursor.lastrowid
        return await self.run(op,True)

    async def giveup(self, room_id):
        def op(c):
            now=time.time()
            expired=self._expire_challenges(c,now,room_id)
            if expired:return expired[0]
            r=c.execute('SELECT * FROM rooms WHERE room_id=?',(room_id,)).fetchone()
            if not r or not r['current_problem_id']: raise GameError('当前没有正在做的题。')
            rr=c.execute('SELECT * FROM room_rounds WHERE room_id=? AND generation=?',(room_id,r['current_generation'])).fetchone()
            settlement=self._settle_challenge(c,rr,now,'giveup')
            c.execute("UPDATE room_rounds SET status=CASE WHEN status='solved' THEN 'closed' ELSE 'given_up' END,finished_at=? WHERE room_id=? AND generation=?",(now,room_id,r['current_generation']))
            c.execute('UPDATE rooms SET current_problem_id=NULL,current_generation=current_generation+1,updated_at=? WHERE room_id=?',(time.time(),room_id))
            return settlement
        return await self.run(op,True)

    def _settle_challenge(self,c,round_,now,reason):
        challenge=c.execute("SELECT * FROM round_challenges WHERE round_id=? AND state='active'",(round_['round_id'],)).fetchone()
        if not challenge:return None
        if round_['first_blood_user_id'] is not None:
            c.execute("UPDATE round_challenges SET state='succeeded',end_reason='ac',settled_at=? WHERE round_id=?",(now,round_['round_id']))
            return None
        full=challenge['penalty']
        penalty=full if reason=='timeout' else abandonment_penalty(full,now-(challenge['deadline']-challenge['time_limit']),challenge['time_limit'])
        before=c.execute('SELECT rating FROM users WHERE platform_id=? AND user_id=?',(challenge['platform_id'],challenge['user_id'])).fetchone()[0]
        after=max(0,before-penalty)
        c.execute('UPDATE users SET rating=? WHERE platform_id=? AND user_id=?',(after,challenge['platform_id'],challenge['user_id']))
        c.execute("UPDATE round_challenges SET state='failed',end_reason=?,settled_at=?,rating_before=?,rating_after=?,charged=? WHERE round_id=?",
                  (reason,now,before,after,before-after,round_['round_id']))
        return {'round_id':round_['round_id'],'room_id':round_['room_id'],'user_id':challenge['user_id'],'penalty':before-after,'rating':after,'reason':reason}

    def _expire_challenges(self,c,now,room_id=None):
        sql="SELECT rr.* FROM round_challenges ch JOIN room_rounds rr ON rr.round_id=ch.round_id WHERE ch.state='active' AND ch.deadline<=?"
        params=(now,)
        if room_id is not None:sql+=' AND rr.room_id=?';params+=(room_id,)
        expired=[]
        for row in c.execute(sql+' ORDER BY ch.deadline,ch.round_id',params).fetchall():
            settled=self._settle_challenge(c,row,now,'timeout')
            if settled:
                c.execute("UPDATE room_rounds SET status='given_up',finished_at=? WHERE round_id=?",(now,row['round_id']))
                c.execute('''UPDATE rooms SET current_problem_id=NULL,current_generation=current_generation+1,updated_at=?
                  WHERE room_id=? AND current_generation=? AND current_problem_id IS NOT NULL''',(now,row['room_id'],row['generation']))
                expired.append(settled)
        return expired

    async def expire_challenges(self,room_id=None):
        # Avoid opening a write transaction when no deadline is due (incl. log).
        now=time.time()
        due=await self.run(lambda c:c.execute("SELECT 1 FROM round_challenges ch JOIN room_rounds rr ON rr.round_id=ch.round_id WHERE ch.state='active' AND ch.deadline<=?"+
                   (' AND rr.room_id=?' if room_id is not None else '')+' LIMIT 1',(now,room_id) if room_id is not None else (now,)).fetchone())
        if not due:return []
        return await self.run(lambda c:self._expire_challenges(c,time.time(),room_id),True)

    async def challenge(self,round_id):
        return await self.run(lambda c:_dict(c.execute('SELECT * FROM round_challenges WHERE round_id=?',(round_id,)).fetchone()))

    async def latest_challenge(self,room_id):
        return await self.run(lambda c:_dict(c.execute('''SELECT ch.* FROM round_challenges ch WHERE ch.round_id=(
          SELECT round_id FROM room_rounds WHERE room_id=? ORDER BY round_id DESC LIMIT 1)''',(room_id,)).fetchone()))

    async def reserve(self, who, round_, message_id, content):
        def op(c):
            self._expire_challenges(c,time.time(),who.room_id)
            current=c.execute('SELECT current_generation,current_problem_id FROM rooms WHERE room_id=?',(who.room_id,)).fetchone()
            if not current or current['current_generation']!=round_['generation'] or not current['current_problem_id']:
                raise GameError('本轮已结束或超时，请先 new 抽下一题。')
            old=c.execute('SELECT * FROM submissions WHERE room_id=? AND message_id=?',(who.room_id,message_id)).fetchone()
            if old: return dict(old),False
            late=c.execute('SELECT 1 FROM late_submissions WHERE room_id=? AND message_id=?',(who.room_id,message_id)).fetchone()
            if late:return {},False
            cur=c.execute('INSERT INTO submissions(round_id,room_id,platform_id,user_id,message_id,content,submitted_at) VALUES(?,?,?,?,?,?,?)',
                (round_['round_id'],who.room_id,who.platform_id,who.user_id,message_id,content,time.time()))
            return {'submission_id':cur.lastrowid},True
        return await self.run(op,True)

    async def history(self, round_id, user_id):
        return await self.run(lambda c:[dict(r) for r in c.execute("SELECT content,verdict,feedback FROM submissions WHERE round_id=? AND user_id=? AND verdict NOT IN ('PENDING','STALE') ORDER BY submission_id",(round_id,user_id))])

    async def appeal(self, who, message_id, reason):
        def save(c):
            duplicate = c.execute('SELECT appeal_id FROM judgment_appeals WHERE room_id=? AND message_id=?',
                                  (who.room_id, message_id)).fetchone()
            if duplicate:
                return duplicate[0]
            query = """SELECT round_id,content,verdict,feedback,judge_model,submitted_at,submission_id AS id,0 AS late
                       FROM submissions WHERE room_id=? AND user_id=? AND verdict IN ('AC','WA','UNCERTAIN')
                       UNION ALL SELECT round_id,content,verdict,feedback,judge_model,submitted_at,late_id,1
                       FROM late_submissions WHERE room_id=? AND user_id=? AND verdict IN ('AC','WA','UNCERTAIN')"""
            scope = (who.room_id, who.user_id) * 2
            last = c.execute('SELECT round_id FROM (' + query + ') ORDER BY submitted_at DESC,late DESC,id DESC LIMIT 1', scope).fetchone()
            if not last:
                raise GameError('本房间还没有你可以申诉的判定。')
            snapshot = c.execute('SELECT problem_snapshot FROM room_rounds WHERE round_id=?', (last[0],)).fetchone()[0]
            turns = [dict(row) for row in c.execute('SELECT * FROM (' + query + ') WHERE round_id=? ORDER BY submitted_at,late,id', (*scope,last[0]))]
            return c.execute("""INSERT INTO judgment_appeals(room_id,user_id,message_id,round_id,reason,
                                problem_snapshot,transcript,created_at) VALUES(?,?,?,?,?,?,?,?)""",
                             (who.room_id, who.user_id, message_id, last[0], reason, snapshot,
                              json.dumps(turns, ensure_ascii=False), time.time())).lastrowid
        return await self.run(save, True)

    async def latest_judged(self,round_id,user_id):
        return await self.run(lambda c:_dict(c.execute("SELECT content,verdict,feedback,judge_model FROM submissions WHERE round_id=? AND user_id=? AND verdict NOT IN ('PENDING','STALE') ORDER BY submission_id DESC LIMIT 1",(round_id,user_id)).fetchone()))

    async def finish(self, who, round_, sid, judgment, model, rating):
        def op(c):
            now=time.time()
            self._expire_challenges(c,now,who.room_id)
            sub=c.execute('SELECT * FROM submissions WHERE submission_id=?',(sid,)).fetchone()
            if sub['verdict']!='PENDING': return {'duplicate':True,'feedback':sub['feedback']}
            r=c.execute('SELECT * FROM rooms WHERE room_id=?',(who.room_id,)).fetchone()
            rr=c.execute('SELECT * FROM room_rounds WHERE round_id=?',(round_['round_id'],)).fetchone()
            stale=r['current_generation']!=round_['generation'] or rr['status'] not in ('active','solved')
            verdict='STALE' if stale else judgment.verdict
            feedback='题目已放弃或切换，本次结果不计入。' if stale else judgment.feedback
            c.execute('UPDATE submissions SET verdict=?,feedback=?,judge_model=? WHERE submission_id=?',(verdict,feedback,model,sid))
            user=c.execute('SELECT * FROM users WHERE platform_id=? AND user_id=?',(who.platform_id,who.user_id)).fetchone()
            before=after=user['rating']; scored=False
            if verdict=='AC':
                c.execute("UPDATE round_challenges SET state='succeeded',end_reason='ac',settled_at=? WHERE round_id=? AND state='active'",(now,rr['round_id']))
                previous=c.execute('SELECT 1 FROM solves WHERE platform_id=? AND user_id=? AND problem_id=? AND scored=1',(who.platform_id,who.user_id,rr['problem_id'])).fetchone()
                already=c.execute('SELECT 1 FROM solves WHERE round_id=? AND user_id=?',(rr['round_id'],who.user_id)).fetchone()
                # 首个 AC 占用首杀，即使该用户历史已做过该题，也不把首杀转给后来者。
                first=rr['first_blood_user_id'] is None
                if first:
                    c.execute("UPDATE room_rounds SET first_blood_user_id=?,status='solved',finished_at=? WHERE round_id=? AND first_blood_user_id IS NULL",(who.user_id,time.time(),rr['round_id']))
                scored=first and not previous and not already
                difficulty=Problem.load(rr['problem_snapshot']).normalized_rating
                if scored:
                    after=rating.next(before,user['scored_solve_count'],difficulty)
                    c.execute('UPDATE users SET rating=?,scored_solve_count=scored_solve_count+1,rating_version=? WHERE platform_id=? AND user_id=?',(after,self.config.rating_version,who.platform_id,who.user_id))
                if not already and (scored or self.config.record_practice):
                    c.execute('''INSERT INTO solves(platform_id,user_id,problem_id,room_id,round_id,scored,rating_before,rating_after,difficulty,rating_version,created_at)
                     VALUES(?,?,?,?,?,?,?,?,?,?,?)''',(who.platform_id,who.user_id,rr['problem_id'],who.room_id,rr['round_id'],int(scored),before,after,difficulty,self.config.rating_version,time.time()))
            return {'verdict':verdict,'feedback':feedback,'scored':scored,'rating':after,'delta':after-before}
        return await self.run(op,True)

    async def late_target(self,who,problem_id=None):
        def op(c):
            current=c.execute('SELECT rr.* FROM room_rounds rr JOIN rooms r ON r.room_id=rr.room_id AND r.current_generation=rr.generation WHERE r.room_id=? AND r.current_problem_id IS NOT NULL',(who.room_id,)).fetchone()
            if problem_id:
                row=c.execute("SELECT * FROM room_rounds WHERE room_id=? AND lower(problem_id)=lower(?) AND status IN ('solved','given_up','closed') ORDER BY round_id DESC LIMIT 1",(who.room_id,problem_id)).fetchone()
            else:
                if not current or current['status']!='active':
                    raise GameError('当前没有新开的活动题，请用 late 题号 做法 指定补交题目。')
                row=c.execute("SELECT * FROM room_rounds WHERE room_id=? AND round_id<? AND status IN ('solved','given_up','closed') ORDER BY round_id DESC LIMIT 1",(who.room_id,current['round_id'])).fetchone()
            if not row:raise GameError('本房间没有对应的已通过或已放弃题目；当前活动题请用 submit。')
            return dict(row)
        return await self.run(op)

    async def reserve_late(self,who,target,message_id,content):
        def op(c):
            if c.execute('SELECT 1 FROM submissions WHERE room_id=? AND message_id=?',(who.room_id,message_id)).fetchone() or c.execute('SELECT 1 FROM late_submissions WHERE room_id=? AND message_id=?',(who.room_id,message_id)).fetchone():return None
            row=c.execute('SELECT * FROM room_rounds WHERE round_id=? AND room_id=?',(target['round_id'],who.room_id)).fetchone()
            if not row or row['status'] not in ('solved','given_up','closed'):raise GameError('该题尚未结束，请用 submit。')
            return c.execute('INSERT INTO late_submissions(round_id,room_id,platform_id,user_id,message_id,content,submitted_at) VALUES(?,?,?,?,?,?,?)',(target['round_id'],who.room_id,who.platform_id,who.user_id,message_id,content,time.time())).lastrowid
        return await self.run(op,True)

    async def late_history(self,round_id,user_id):
        return await self.run(lambda c:[dict(r) for r in c.execute("""SELECT content,verdict,feedback FROM (
          SELECT content,verdict,feedback,submitted_at,0 AS source,submission_id AS id FROM submissions WHERE round_id=? AND user_id=?
          UNION ALL SELECT content,verdict,feedback,submitted_at,1 AS source,late_id AS id FROM late_submissions WHERE round_id=? AND user_id=?)
          WHERE verdict NOT IN ('PENDING','STALE') ORDER BY submitted_at,source,id""",(round_id,user_id,round_id,user_id))])

    async def finish_late(self,who,target,sid,j,model):
        def op(c):
            sub=c.execute('SELECT * FROM late_submissions WHERE late_id=? AND room_id=? AND user_id=?',(sid,who.room_id,who.user_id)).fetchone()
            if not sub or sub['verdict']!='PENDING':return False
            c.execute('UPDATE late_submissions SET verdict=?,feedback=?,judge_model=? WHERE late_id=?',(j.verdict,j.feedback,model,sid))
            if j.verdict=='AC' and self.config.record_practice:
                rating=c.execute('SELECT rating FROM users WHERE platform_id=? AND user_id=?',(who.platform_id,who.user_id)).fetchone()[0]
                difficulty=Problem.load(target['problem_snapshot']).normalized_rating
                c.execute('INSERT OR IGNORE INTO solves(platform_id,user_id,problem_id,room_id,round_id,scored,rating_before,rating_after,difficulty,rating_version,created_at) VALUES(?,?,?,?,?,0,?,?,?,?,?)',(who.platform_id,who.user_id,target['problem_id'],who.room_id,target['round_id'],rating,rating,difficulty,self.config.rating_version,time.time()))
            return True
        return await self.run(op,True)

    async def chat(self, who, messages=None):
        if messages is None:
            row=await self.run(lambda c:c.execute('SELECT messages FROM chat_sessions WHERE room_id=? AND user_id=?',(who.room_id,who.user_id)).fetchone())
            return json.loads(row[0]) if row else []
        await self.run(lambda c:c.execute('INSERT INTO chat_sessions VALUES(?,?,?,?,?) ON CONFLICT(room_id,user_id) DO UPDATE SET messages=excluded.messages,updated_at=excluded.updated_at',
                      (who.room_id,who.platform_id,who.user_id,json.dumps(messages,ensure_ascii=False),time.time())),True)

    async def leaderboard(self, room_id):
        return await self.run(lambda c:[dict(r) for r in c.execute('''SELECT u.*,m.display_name AS room_name,
          (SELECT COUNT(*) FROM solves s WHERE s.room_id=m.room_id AND s.user_id=m.user_id AND s.scored=1) AS room_solves
          FROM room_members m JOIN users u ON u.platform_id=m.platform_id AND u.user_id=m.user_id
          WHERE m.room_id=? AND EXISTS(SELECT 1 FROM solves s WHERE s.room_id=m.room_id AND s.user_id=m.user_id AND s.scored=1)
          ORDER BY u.rating DESC,u.scored_solve_count DESC,u.user_id''',(room_id,))])

    async def accepted_log(self, who, page=1, page_size=20):
        """Read this user's AC problems across rooms on the same platform.

        Submissions retain practice AC even when record_practice is disabled.
        Solves also cover historical records whose submission is unavailable.
        Only return the latest accepted round's public problem metadata.
        page_size=None returns all distinct problems in the same read snapshot.
        """
        if page < 1 or (page_size is not None and page_size < 1):
            raise ValueError('page and page_size must be positive')
        history = '''WITH accepted AS (
          SELECT rr.problem_id,rr.round_id,s.submitted_at AS accepted_at
          FROM submissions s JOIN room_rounds rr ON rr.round_id=s.round_id AND rr.room_id=s.room_id
          WHERE s.platform_id=? AND s.user_id=? AND s.verdict='AC'
          UNION ALL
          SELECT rr.problem_id,rr.round_id,s.submitted_at
          FROM late_submissions s JOIN room_rounds rr ON rr.round_id=s.round_id AND rr.room_id=s.room_id
          WHERE s.platform_id=? AND s.user_id=? AND s.verdict='AC'
          UNION ALL
          SELECT s.problem_id,s.round_id,s.created_at FROM solves s
          WHERE s.platform_id=? AND s.user_id=?
        ), ranked AS (
          SELECT *,ROW_NUMBER() OVER (
            PARTITION BY problem_id ORDER BY accepted_at DESC,round_id DESC
          ) AS position FROM accepted
        ), unique_ac AS (SELECT * FROM ranked WHERE position=1) '''
        params=(who.platform_id,who.user_id)*3
        def op(c):
            # Keep count and page in the same read snapshot during concurrent AC.
            c.execute('BEGIN')
            total=c.execute(history+'SELECT COUNT(*) FROM unique_ac',params).fetchone()[0]
            rows=c.execute(history+'''SELECT a.problem_id,a.accepted_at,
              json_extract(rr.problem_snapshot,'$.title') AS title,
              json_extract(rr.problem_snapshot,'$.normalized_rating') AS difficulty
              FROM unique_ac a JOIN room_rounds rr ON rr.round_id=a.round_id
              ORDER BY a.accepted_at DESC,a.problem_id LIMIT ? OFFSET ?''',
              params+((-1,0) if page_size is None else (page_size,(page-1)*page_size))).fetchall()
            return total,[dict(row) for row in rows]
        return await self.run(op)

    async def refresh_member_names(self, room_id, members):
        def op(c):
            for user_id,name in members:
                if name:
                    c.execute('UPDATE room_members SET display_name=? WHERE room_id=? AND user_id=?',(str(name),room_id,str(user_id)))
        await self.run(op,True)

    async def recalculate(self, strategy):
        def op(c):
            c.execute('UPDATE users SET rating=1200,scored_solve_count=0,rating_version=?',(self.config.rating_version,))
            events=c.execute('''SELECT created_at AS event_time,0 AS kind,solve_id AS id FROM solves WHERE scored=1
              UNION ALL SELECT settled_at,1,round_id FROM round_challenges WHERE state='failed'
              ORDER BY event_time,kind,id''').fetchall()
            for event in events:
                if event['kind']==1:
                    penalty=c.execute('SELECT * FROM round_challenges WHERE round_id=?',(event['id'],)).fetchone()
                    user=c.execute('SELECT rating FROM users WHERE platform_id=? AND user_id=?',(penalty['platform_id'],penalty['user_id'])).fetchone()
                    # Reproduce the original assessed amount, capped at balance.
                    amount=penalty['penalty'] if penalty['end_reason']=='timeout' else abandonment_penalty(penalty['penalty'],penalty['settled_at']-(penalty['deadline']-penalty['time_limit']),penalty['time_limit'])
                    after=max(0,user['rating']-amount)
                    c.execute('UPDATE users SET rating=? WHERE platform_id=? AND user_id=?',(after,penalty['platform_id'],penalty['user_id']))
                    c.execute('UPDATE round_challenges SET rating_before=?,rating_after=?,charged=? WHERE round_id=?',(user['rating'],after,user['rating']-after,penalty['round_id']))
                    continue
                s=c.execute('SELECT * FROM solves WHERE solve_id=?',(event['id'],)).fetchone()
                u=c.execute('SELECT * FROM users WHERE platform_id=? AND user_id=?',(s['platform_id'],s['user_id'])).fetchone()
                after=strategy.next(u['rating'],u['scored_solve_count'],s['difficulty'])
                c.execute('UPDATE solves SET rating_before=?,rating_after=?,rating_version=? WHERE solve_id=?',(u['rating'],after,self.config.rating_version,s['solve_id']))
                c.execute('UPDATE users SET rating=?,scored_solve_count=scored_solve_count+1 WHERE platform_id=? AND user_id=?',(after,s['platform_id'],s['user_id']))
        await self.run(op,True)

    async def backup(self, destination):
        def op(c):
            with sqlite3.connect(destination) as target: c.backup(target)
        await self.run(op)


def _dict(row):
    return dict(row) if row else None
