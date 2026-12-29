import sqlite3
from datetime import datetime, timedelta
from typing import List, Optional

from src.models import Keyword, KeywordResult, Project, Proxy


class Database:
    def __init__(self, db_path: str = "open_serp_checker.db"):
        self.db_path = db_path
        self.init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def init_db(self):
        conn = self._connect()
        cursor = conn.cursor()

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS projects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT DEFAULT '',
                domain TEXT DEFAULT '',
                default_geo TEXT DEFAULT 'us',
                default_interval_hours INTEGER DEFAULT 24,
                default_max_position INTEGER DEFAULT 100,
                default_results_per_page INTEGER DEFAULT 10,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS proxies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                type TEXT NOT NULL,
                provider TEXT NOT NULL,
                username TEXT,
                password TEXT,
                host TEXT,
                port INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS keywords (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL,
                term TEXT NOT NULL,
                geo TEXT NOT NULL DEFAULT 'us',
                engine TEXT NOT NULL DEFAULT 'bing',
                interval_hours INTEGER NOT NULL DEFAULT 24,
                max_position INTEGER NOT NULL DEFAULT 100,
                results_per_page INTEGER NOT NULL DEFAULT 10,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_run_at TEXT,
                FOREIGN KEY (project_id) REFERENCES projects (id) ON DELETE CASCADE
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_keywords_project ON keywords(project_id)')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS keyword_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                keyword_id INTEGER NOT NULL,
                timestamp TEXT NOT NULL,
                position INTEGER,
                url TEXT,
                found INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (keyword_id) REFERENCES keywords (id) ON DELETE CASCADE
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_keyword_results_kw_ts ON keyword_results(keyword_id, timestamp DESC)')

        existing_cols = {row[1] for row in cursor.execute('PRAGMA table_info(keyword_results)').fetchall()}
        if 'status' not in existing_cols:
            cursor.execute("ALTER TABLE keyword_results ADD COLUMN status TEXT NOT NULL DEFAULT 'ok'")
        if 'error' not in existing_cols:
            cursor.execute("ALTER TABLE keyword_results ADD COLUMN error TEXT")
        if 'bytes_downloaded' not in existing_cols:
            cursor.execute("ALTER TABLE keyword_results ADD COLUMN bytes_downloaded INTEGER NOT NULL DEFAULT 0")

        proj_cols = {row[1] for row in cursor.execute('PRAGMA table_info(projects)').fetchall()}
        if 'default_proxy_id' not in proj_cols:
            cursor.execute("ALTER TABLE projects ADD COLUMN default_proxy_id INTEGER REFERENCES proxies(id) ON DELETE SET NULL")
        if 'default_engine' not in proj_cols:
            cursor.execute("ALTER TABLE projects ADD COLUMN default_engine TEXT NOT NULL DEFAULT 'google'")
        if 'google_variant' not in proj_cols:
            cursor.execute("ALTER TABLE projects ADD COLUMN google_variant TEXT NOT NULL DEFAULT 'legacy'")

        kw_cols = {row[1] for row in cursor.execute('PRAGMA table_info(keywords)').fetchall()}
        if 'proxy_id' not in kw_cols:
            cursor.execute("ALTER TABLE keywords ADD COLUMN proxy_id INTEGER REFERENCES proxies(id) ON DELETE SET NULL")

        # Proxy mode + IP blocklist columns.
        proxy_cols = {row[1] for row in cursor.execute('PRAGMA table_info(proxies)').fetchall()}
        if 'mode' not in proxy_cols:
            cursor.execute("ALTER TABLE proxies ADD COLUMN mode TEXT NOT NULL DEFAULT 'rotating'")
        if 'sticky_duration_min' not in proxy_cols:
            cursor.execute("ALTER TABLE proxies ADD COLUMN sticky_duration_min INTEGER")
        if 'sticky_sessions' not in proxy_cols:
            cursor.execute("ALTER TABLE proxies ADD COLUMN sticky_sessions INTEGER NOT NULL DEFAULT 1")
        if 'ip_blocklist_enabled' not in proxy_cols:
            cursor.execute("ALTER TABLE proxies ADD COLUMN ip_blocklist_enabled INTEGER NOT NULL DEFAULT 0")
        if 'ip_blocklist_ttl_days' not in proxy_cols:
            cursor.execute("ALTER TABLE proxies ADD COLUMN ip_blocklist_ttl_days INTEGER NOT NULL DEFAULT 1")
        if 'provisioning_notes' not in proxy_cols:
            cursor.execute("ALTER TABLE proxies ADD COLUMN provisioning_notes TEXT")
        if 'enabled_for_testing' not in proxy_cols:
            cursor.execute("ALTER TABLE proxies ADD COLUMN enabled_for_testing INTEGER NOT NULL DEFAULT 0")

        # IP outcome log — per proxy per exit IP, used by the blocklist retry logic
        # and by long-term reputation stats. Rows older than the proxy's TTL are purged.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS proxy_ip_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                proxy_id INTEGER NOT NULL,
                exit_ip TEXT NOT NULL,
                seen_at TEXT NOT NULL,
                was_blocked INTEGER NOT NULL DEFAULT 0,
                block_reason TEXT,
                engine TEXT,
                FOREIGN KEY (proxy_id) REFERENCES proxies (id) ON DELETE CASCADE
            )
        ''')
        cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_proxy_ip_log_lookup '
            'ON proxy_ip_log(proxy_id, exit_ip, seen_at DESC)'
        )

        # Proxy test runs — one row per test invocation (4.1).
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS proxy_test_runs (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                provider_id    INTEGER NOT NULL,
                matrix_run_id  TEXT,
                test_name      TEXT NOT NULL,
                preset         TEXT,
                started_at     TEXT NOT NULL,
                finished_at    TEXT,
                status         TEXT NOT NULL DEFAULT 'running',
                summary_json   TEXT,
                notes          TEXT,
                FOREIGN KEY (provider_id) REFERENCES proxies (id) ON DELETE CASCADE
            )
        ''')
        cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_ptr_provider '
            'ON proxy_test_runs(provider_id, started_at DESC)'
        )
        cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_ptr_matrix '
            'ON proxy_test_runs(matrix_run_id)'
        )

        # 4.9: relax provider_id to NULLABLE so local_baseline runs (no provider)
        # can share this table. SQLite has no ALTER COLUMN — rebuild guarded by
        # a PRAGMA check on the notnull flag.
        pid_col = next(
            (r for r in cursor.execute('PRAGMA table_info(proxy_test_runs)').fetchall()
             if r[1] == 'provider_id'),
            None,
        )
        if pid_col and pid_col[3] == 1:  # notnull == 1
            cursor.execute('PRAGMA foreign_keys = OFF')
            cursor.execute('''
                CREATE TABLE proxy_test_runs_new (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider_id    INTEGER,
                    matrix_run_id  TEXT,
                    test_name      TEXT NOT NULL,
                    preset         TEXT,
                    started_at     TEXT NOT NULL,
                    finished_at    TEXT,
                    status         TEXT NOT NULL DEFAULT 'running',
                    summary_json   TEXT,
                    notes          TEXT,
                    FOREIGN KEY (provider_id) REFERENCES proxies (id) ON DELETE CASCADE
                )
            ''')
            cursor.execute(
                'INSERT INTO proxy_test_runs_new '
                '(id, provider_id, matrix_run_id, test_name, preset, '
                ' started_at, finished_at, status, summary_json, notes) '
                'SELECT id, provider_id, matrix_run_id, test_name, preset, '
                '       started_at, finished_at, status, summary_json, notes '
                'FROM proxy_test_runs'
            )
            cursor.execute('DROP TABLE proxy_test_runs')
            cursor.execute('ALTER TABLE proxy_test_runs_new RENAME TO proxy_test_runs')
            cursor.execute(
                'CREATE INDEX IF NOT EXISTS idx_ptr_provider '
                'ON proxy_test_runs(provider_id, started_at DESC)'
            )
            cursor.execute(
                'CREATE INDEX IF NOT EXISTS idx_ptr_matrix '
                'ON proxy_test_runs(matrix_run_id)'
            )
            cursor.execute('PRAGMA foreign_keys = ON')

        # 4.10: engine axis. Add browser_engine column if missing; backfill
        # existing rows to 'chromium_stealth' (the historical hardcoded value).
        cols_now = {r[1] for r in cursor.execute(
            'PRAGMA table_info(proxy_test_runs)'
        ).fetchall()}
        if 'browser_engine' not in cols_now:
            cursor.execute(
                "ALTER TABLE proxy_test_runs ADD COLUMN "
                "browser_engine TEXT NOT NULL DEFAULT 'chromium_stealth'"
            )
        if 'bandwidth_tier' not in cols_now:
            cursor.execute(
                "ALTER TABLE proxy_test_runs ADD COLUMN "
                "bandwidth_tier TEXT NOT NULL DEFAULT 'default'"
            )
        if 'flow' not in cols_now:
            cursor.execute(
                "ALTER TABLE proxy_test_runs ADD COLUMN "
                "flow TEXT NOT NULL DEFAULT 'direct'"
            )

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS proxy_test_queries (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id          INTEGER NOT NULL,
                keyword         TEXT,
                exit_ip         TEXT,
                exit_country    TEXT,
                sticky_ip_held  INTEGER,
                http_status     INTEGER,
                got_429         INTEGER,
                bytes_wire      INTEGER,
                latency_ms      INTEGER,
                passed          INTEGER,
                blocked_reason  TEXT,
                retry_attempted INTEGER NOT NULL DEFAULT 0,
                retry_passed    INTEGER,
                raw_json        TEXT,
                FOREIGN KEY (run_id) REFERENCES proxy_test_runs (id) ON DELETE CASCADE
            )
        ''')
        cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_ptq_run ON proxy_test_queries(run_id)'
        )

        conn.commit()
        conn.close()

    # ---------- Projects ----------

    def _row_to_project(self, row) -> Project:
        return Project(
            id=row[0],
            name=row[1],
            description=row[2] or "",
            domain=row[3] or "",
            default_geo=row[4],
            default_interval_hours=row[5],
            default_max_position=row[6],
            default_results_per_page=row[7],
            created_at=datetime.fromisoformat(row[8]),
            updated_at=datetime.fromisoformat(row[9]),
            default_proxy_id=row[10] if len(row) > 10 else None,
            default_engine=row[11] if len(row) > 11 else "google",
            google_variant=row[12] if len(row) > 12 else "legacy",
        )

    def create_project(self, project: Project) -> int:
        conn = self._connect()
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO projects (name, description, domain, default_geo,
                default_interval_hours, default_max_position, default_results_per_page,
                created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            project.name, project.description, project.domain, project.default_geo,
            project.default_interval_hours, project.default_max_position, project.default_results_per_page,
            project.created_at.isoformat(), project.updated_at.isoformat(),
        ))
        project_id = cursor.lastrowid
        conn.commit()
        conn.close()
        return project_id

    def get_project(self, project_id: int) -> Optional[Project]:
        conn = self._connect()
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM projects WHERE id = ?', (project_id,))
        row = cursor.fetchone()
        conn.close()
        return self._row_to_project(row) if row else None

    def get_all_projects(self) -> List[Project]:
        conn = self._connect()
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM projects ORDER BY id DESC')
        rows = cursor.fetchall()
        conn.close()
        return [self._row_to_project(r) for r in rows]

    def update_project(self, project_id: int, **fields) -> None:
        allowed = {
            'name', 'description', 'domain', 'default_geo', 'default_engine',
            'default_interval_hours', 'default_max_position', 'default_results_per_page',
            'default_proxy_id', 'google_variant',
        }
        nullable = {'default_proxy_id'}
        updates = {
            k: v for k, v in fields.items()
            if k in allowed and (v is not None or k in nullable)
        }
        if not updates:
            return
        updates['updated_at'] = datetime.utcnow().isoformat()
        cols = ', '.join(f'{k}=?' for k in updates)
        conn = self._connect()
        conn.execute(f'UPDATE projects SET {cols} WHERE id=?', (*updates.values(), project_id))
        conn.commit()
        conn.close()

    def delete_project(self, project_id: int) -> bool:
        conn = self._connect()
        cursor = conn.execute('DELETE FROM projects WHERE id = ?', (project_id,))
        conn.commit()
        deleted = cursor.rowcount > 0
        conn.close()
        return deleted

    def count_keywords_by_project(self) -> dict:
        conn = self._connect()
        rows = conn.execute(
            'SELECT project_id, COUNT(*) FROM keywords GROUP BY project_id'
        ).fetchall()
        conn.close()
        return {r[0]: r[1] for r in rows}

    # ---------- Proxies ----------

    def _row_to_proxy(self, row) -> Proxy:
        # Columns after schema migration: id, name, type, provider, username, password,
        # host, port, created_at, updated_at, mode, sticky_duration_min,
        # sticky_sessions, ip_blocklist_enabled, ip_blocklist_ttl_days
        d = dict(row)
        return Proxy(
            id=d['id'], name=d['name'], type=d['type'], provider=d['provider'],
            username=d.get('username'), password=d.get('password'),
            host=d.get('host'), port=d.get('port'),
            mode=d.get('mode') or 'rotating',
            sticky_duration_min=d.get('sticky_duration_min'),
            sticky_sessions=d.get('sticky_sessions') or 1,
            ip_blocklist_enabled=bool(d.get('ip_blocklist_enabled') or 0),
            ip_blocklist_ttl_days=d.get('ip_blocklist_ttl_days') or 1,
            provisioning_notes=d.get('provisioning_notes'),
            enabled_for_testing=bool(d.get('enabled_for_testing') or 0),
            created_at=datetime.fromisoformat(d['created_at']),
            updated_at=datetime.fromisoformat(d['updated_at']),
        )

    def create_proxy(self, proxy: Proxy) -> int:
        conn = self._connect()
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO proxies (name, type, provider, username, password, host, port,
                mode, sticky_duration_min, sticky_sessions,
                ip_blocklist_enabled, ip_blocklist_ttl_days,
                provisioning_notes, enabled_for_testing,
                created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            proxy.name, proxy.type, proxy.provider, proxy.username, proxy.password,
            proxy.host, proxy.port,
            proxy.mode, proxy.sticky_duration_min, proxy.sticky_sessions,
            1 if proxy.ip_blocklist_enabled else 0, proxy.ip_blocklist_ttl_days,
            proxy.provisioning_notes, 1 if proxy.enabled_for_testing else 0,
            proxy.created_at.isoformat(), proxy.updated_at.isoformat(),
        ))
        proxy_id = cursor.lastrowid
        conn.commit()
        conn.close()
        return proxy_id

    def get_proxy(self, proxy_id: int) -> Optional[Proxy]:
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        row = conn.execute('SELECT * FROM proxies WHERE id = ?', (proxy_id,)).fetchone()
        conn.close()
        return self._row_to_proxy(row) if row else None

    def get_all_proxies(self) -> List[Proxy]:
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        rows = conn.execute('SELECT * FROM proxies ORDER BY id ASC').fetchall()
        conn.close()
        return [self._row_to_proxy(r) for r in rows]

    def update_proxy(self, proxy_id: int, **fields) -> None:
        allowed = {
            'name', 'type', 'provider', 'username', 'password', 'host', 'port',
            'mode', 'sticky_duration_min', 'sticky_sessions',
            'ip_blocklist_enabled', 'ip_blocklist_ttl_days',
            'provisioning_notes', 'enabled_for_testing',
        }
        nullable = {'sticky_duration_min', 'provisioning_notes'}
        updates = {
            k: v for k, v in fields.items()
            if k in allowed and (v is not None or k in nullable)
        }
        if 'ip_blocklist_enabled' in updates and not isinstance(updates['ip_blocklist_enabled'], int):
            updates['ip_blocklist_enabled'] = 1 if updates['ip_blocklist_enabled'] else 0
        if 'enabled_for_testing' in updates and not isinstance(updates['enabled_for_testing'], int):
            updates['enabled_for_testing'] = 1 if updates['enabled_for_testing'] else 0
        if not updates:
            return
        updates['updated_at'] = datetime.utcnow().isoformat()
        cols = ', '.join(f'{k}=?' for k in updates)
        conn = self._connect()
        conn.execute(f'UPDATE proxies SET {cols} WHERE id=?', (*updates.values(), proxy_id))
        conn.commit()
        conn.close()

    # ---------- Proxy IP log (blocklist + reputation) ----------

    def log_proxy_ip(self, proxy_id: int, exit_ip: str,
                     was_blocked: bool = False, block_reason: Optional[str] = None,
                     engine: Optional[str] = None) -> None:
        conn = self._connect()
        conn.execute(
            'INSERT INTO proxy_ip_log (proxy_id, exit_ip, seen_at, was_blocked, block_reason, engine) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (proxy_id, exit_ip, datetime.utcnow().isoformat(),
             1 if was_blocked else 0, block_reason, engine),
        )
        conn.commit()
        conn.close()

    def is_ip_blocklisted(self, proxy_id: int, exit_ip: str, ttl_days: int) -> bool:
        """True if this proxy has recorded a block for `exit_ip` within the TTL window."""
        cutoff = (datetime.utcnow() - timedelta(days=ttl_days)).isoformat()
        conn = self._connect()
        row = conn.execute(
            'SELECT 1 FROM proxy_ip_log '
            'WHERE proxy_id = ? AND exit_ip = ? AND was_blocked = 1 AND seen_at > ? LIMIT 1',
            (proxy_id, exit_ip, cutoff),
        ).fetchone()
        conn.close()
        return row is not None

    def purge_old_proxy_ip_logs(self, ttl_days: int) -> int:
        """Delete IP log rows older than ttl_days. Returns rows deleted."""
        cutoff = (datetime.utcnow() - timedelta(days=ttl_days)).isoformat()
        conn = self._connect()
        cursor = conn.execute('DELETE FROM proxy_ip_log WHERE seen_at <= ?', (cutoff,))
        conn.commit()
        deleted = cursor.rowcount
        conn.close()
        return deleted

    def delete_proxy(self, proxy_id: int) -> bool:
        conn = self._connect()
        cursor = conn.execute('DELETE FROM proxies WHERE id = ?', (proxy_id,))
        conn.commit()
        deleted = cursor.rowcount > 0
        conn.close()
        return deleted

    def proxy_assignments(self) -> dict:
        """Returns {proxy_id: {'keywords': N, 'projects': M}} for all proxies."""
        conn = self._connect()
        kw_rows = conn.execute(
            'SELECT proxy_id, COUNT(*) FROM keywords WHERE proxy_id IS NOT NULL GROUP BY proxy_id'
        ).fetchall()
        proj_rows = conn.execute(
            'SELECT default_proxy_id, COUNT(*) FROM projects WHERE default_proxy_id IS NOT NULL GROUP BY default_proxy_id'
        ).fetchall()
        conn.close()
        out = {}
        for pid, n in kw_rows:
            out.setdefault(pid, {'keywords': 0, 'projects': 0})['keywords'] = n
        for pid, n in proj_rows:
            out.setdefault(pid, {'keywords': 0, 'projects': 0})['projects'] = n
        return out

    # ---------- Keywords ----------

    def _row_to_keyword(self, row) -> Keyword:
        return Keyword(
            id=row[0],
            project_id=row[1],
            term=row[2],
            geo=row[3],
            engine=row[4],
            interval_hours=row[5],
            max_position=row[6],
            results_per_page=row[7],
            created_at=datetime.fromisoformat(row[8]),
            updated_at=datetime.fromisoformat(row[9]),
            last_run_at=datetime.fromisoformat(row[10]) if row[10] else None,
            proxy_id=row[11] if len(row) > 11 else None,
        )

    def create_keyword(self, keyword: Keyword) -> int:
        conn = self._connect()
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO keywords (project_id, term, geo, engine, interval_hours,
                max_position, results_per_page, created_at, updated_at, last_run_at, proxy_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            keyword.project_id, keyword.term, keyword.geo, keyword.engine,
            keyword.interval_hours, keyword.max_position, keyword.results_per_page,
            keyword.created_at.isoformat(), keyword.updated_at.isoformat(),
            keyword.last_run_at.isoformat() if keyword.last_run_at else None,
            keyword.proxy_id,
        ))
        keyword_id = cursor.lastrowid
        conn.commit()
        conn.close()
        return keyword_id

    def get_keyword(self, keyword_id: int) -> Optional[Keyword]:
        conn = self._connect()
        row = conn.execute('SELECT * FROM keywords WHERE id = ?', (keyword_id,)).fetchone()
        conn.close()
        return self._row_to_keyword(row) if row else None

    def get_keywords_for_project(self, project_id: int) -> List[Keyword]:
        conn = self._connect()
        rows = conn.execute(
            'SELECT * FROM keywords WHERE project_id = ? ORDER BY id ASC',
            (project_id,),
        ).fetchall()
        conn.close()
        return [self._row_to_keyword(r) for r in rows]

    def update_keyword(self, keyword_id: int, **fields) -> None:
        allowed = {'term', 'geo', 'engine', 'interval_hours', 'max_position', 'results_per_page', 'proxy_id'}
        nullable = {'proxy_id'}
        updates = {
            k: v for k, v in fields.items()
            if k in allowed and (v is not None or k in nullable)
        }
        if not updates:
            return
        updates['updated_at'] = datetime.utcnow().isoformat()
        cols = ', '.join(f'{k}=?' for k in updates)
        conn = self._connect()
        conn.execute(f'UPDATE keywords SET {cols} WHERE id=?', (*updates.values(), keyword_id))
        conn.commit()
        conn.close()

    def touch_keyword_run(self, keyword_id: int, ts: datetime) -> None:
        conn = self._connect()
        conn.execute(
            'UPDATE keywords SET last_run_at=?, updated_at=? WHERE id=?',
            (ts.isoformat(), datetime.utcnow().isoformat(), keyword_id),
        )
        conn.commit()
        conn.close()

    def delete_keyword(self, keyword_id: int) -> bool:
        conn = self._connect()
        cursor = conn.execute('DELETE FROM keywords WHERE id = ?', (keyword_id,))
        conn.commit()
        deleted = cursor.rowcount > 0
        conn.close()
        return deleted

    # ---------- Keyword results ----------

    def create_keyword_result(self, result: KeywordResult) -> int:
        conn = self._connect()
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO keyword_results (keyword_id, timestamp, position, url, found, status, error, bytes_downloaded)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            result.keyword_id, result.timestamp.isoformat(),
            result.position, result.url, 1 if result.found else 0,
            result.status, result.error, result.bytes_downloaded,
        ))
        result_id = cursor.lastrowid
        conn.commit()
        conn.close()
        return result_id

    def get_keyword_history(self, keyword_id: int, limit: int = 200) -> List[KeywordResult]:
        conn = self._connect()
        rows = conn.execute(
            'SELECT * FROM keyword_results WHERE keyword_id = ? ORDER BY timestamp ASC LIMIT ?',
            (keyword_id, limit),
        ).fetchall()
        conn.close()
        return [
            KeywordResult(
                id=r[0], keyword_id=r[1],
                timestamp=datetime.fromisoformat(r[2]),
                position=r[3], url=r[4] or "", found=bool(r[5]),
                status=r[6] or "ok", error=r[7],
                bytes_downloaded=r[8] if len(r) > 8 and r[8] is not None else 0,
            )
            for r in rows
        ]

    def get_keyword_summary(self, project_id: int) -> List[dict]:
        """
        For every keyword in the project return: keyword row + latest/1d-ago/7d-ago
        positions. Uses the most recent result in each time window
        (now = latest ever; 1d = latest ≤ now-1d; 7d = latest ≤ now-7d).
        """
        keywords = self.get_keywords_for_project(project_id)
        if not keywords:
            return []

        now = datetime.utcnow()
        cutoff_1d = (now - timedelta(days=1)).isoformat()
        cutoff_7d = (now - timedelta(days=7)).isoformat()

        conn = self._connect()
        rows = []
        for kw in keywords:
            latest = conn.execute(
                'SELECT position, timestamp, status FROM keyword_results '
                "WHERE keyword_id = ? AND status = 'ok' ORDER BY timestamp DESC LIMIT 1",
                (kw.id,),
            ).fetchone()
            latest_any = conn.execute(
                'SELECT status, error FROM keyword_results '
                'WHERE keyword_id = ? ORDER BY timestamp DESC LIMIT 1',
                (kw.id,),
            ).fetchone()
            pos_1d = conn.execute(
                'SELECT position FROM keyword_results '
                "WHERE keyword_id = ? AND status = 'ok' AND timestamp <= ? "
                'ORDER BY timestamp DESC LIMIT 1',
                (kw.id, cutoff_1d),
            ).fetchone()
            pos_7d = conn.execute(
                'SELECT position FROM keyword_results '
                "WHERE keyword_id = ? AND status = 'ok' AND timestamp <= ? "
                'ORDER BY timestamp DESC LIMIT 1',
                (kw.id, cutoff_7d),
            ).fetchone()
            rows.append({
                'keyword': kw.model_dump(mode='json'),
                'latest_position': latest[0] if latest else None,
                'latest_timestamp': latest[1] if latest else None,
                'latest_status': latest_any[0] if latest_any else None,
                'latest_error': latest_any[1] if latest_any else None,
                'position_1d_ago': pos_1d[0] if pos_1d else None,
                'position_7d_ago': pos_7d[0] if pos_7d else None,
            })
        conn.close()
        return rows
