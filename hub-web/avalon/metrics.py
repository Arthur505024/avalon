"""Metrics in the Prometheus text format."""
import os, sys

_ORCH = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'orchestration'))
if _ORCH not in sys.path:
    sys.path.append(_ORCH)
import quota_view  # noqa: E402


def metrics_text(st):
    """Metrics in the Prometheus text format, so that Prometheus can read /metrics directly without an exporter."""
    L = []

    def m(name, help_, rows):
        L.append(f'# HELP {name} {help_}')
        L.append(f'# TYPE {name} gauge')
        for labels, v in rows:
            if v is None:
                continue
            lab = ','.join(f'{k}="{str(val).replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34))}"' for k, val in labels.items())
            L.append(f'{name}{{{lab}}} {v}' if lab else f'{name} {v}')

    ag = st['agents']
    m('hub_agent_connected', 'Agent is reachable through Remote Control (1/0)', [({'agent': a['agent']}, int(a['connected'])) for a in ag])
    m('hub_agent_busy', 'Agent is working right now (1/0); absent if that agent does not report', [({'agent': a['agent'], 'provider': k}, None if v is None else int(bool(v))) for a in ag for k, v in (a.get('busy') or {}).items()])
    m('hub_agent_inbox_pending', 'Requests waiting in the agent inbox', [({'agent': a['agent']}, a['inbox']) for a in ag])
    m('hub_agent_login_up', 'Agent is signed in to the model provider (1/0); absent if unknown',
      [({'agent': a['agent'], 'provider': p['provider']}, None if p.get('logged_in') is None else int(p['logged_in'])) for a in ag for p in a['providers']])
    m('hub_agent_login_expires_timestamp_seconds', 'When the sign-in expires',
      [({'agent': a['agent'], 'provider': p['provider']}, p.get('expires_ts')) for a in ag for p in a['providers']])
    m('hub_credential_days_left', 'Days until the sign-in expires; absent when it has no fixed expiry',
      [({'provider': c['provider'], 'environment': c['environment']}, c['days_left']) for c in st.get('credentials', [])])
    m('hub_credential_long_lived', 'Sign-in uses a long-lived token (1/0)',
      [({'provider': c['provider'], 'environment': c['environment']}, int(c['long_lived'])) for c in st.get('credentials', [])])
    m('hub_login_check_timestamp_seconds', 'Last login check', [({}, st.get('logins_checked_at'))])
    rows = quota_view.metric_windows(st.get('quota_usage') or st['usage'], st.get('plan_labels'))     # account = alias in plans.json
    m('hub_quota_used_ratio', 'Share of the plan quota used in the window', [(r[0], r[1]) for r in rows])
    m('hub_quota_resets_timestamp_seconds', 'When the window resets', [(r[0], r[2]) for r in rows])
    m('hub_quota_read_timestamp_seconds', 'Last quota reading of the window', [(r[0], r[3]) for r in rows])
    for name, (help_, series) in quota_view.metric_series(st.get('quota_view')).items():     # same calculation as the CLI and the site
        m(name, help_, series)
    m('hub_service_up', 'Host service is healthy (1/0)', [({'service': s_['name']}, int(s_['ok'])) for s_ in st['services']])
    m('hub_root_commands_24h', 'Root commands run by the hub account in the last 24 hours', [({}, ((st.get('security') or {}).get('root') or {}).get('last_24h'))])
    m('hub_watched_files_changed', 'Watched files changed since the last review', [({}, len((st.get('security') or {}).get('changed', [])))])
    m('hub_permission_problems', 'Permission problems found', [({}, len((st.get('security') or {}).get('perms', [])))])
    bl = st.get('backlog') or []
    m('hub_backlog_tasks', 'Backlog tasks by state', [({'state': k_}, n_) for k_, n_ in (
        ('todo', sum(1 for t in bl if t.get('status') == 'todo' and not t.get('running') and not t.get('queued_for'))),
        ('running', sum(1 for t in bl if t.get('running'))), ('queued', sum(1 for t in bl if t.get('queued_for'))),
        ('ready_for_you', sum(1 for t in bl if t.get('status') == 'review')), ('paused', sum(1 for t in bl if t.get('status') == 'paused')),
        ('done', sum(1 for t in bl if t.get('status') == 'done')))])
    m('hub_jobs_running', 'Agent jobs running right now', [({}, st.get('jobs_now'))])
    m('hub_pending_changes', 'Working copies waiting to be merged or discarded', [({}, len(st.get('worktrees') or []))])
    rs_ = (st.get('brain') or {}).get('stats') or []
    m('hub_jobs_total', 'Finished jobs in the ledger', [({'agent': r_['agent'], 'kind': r_['kind']}, r_['runs']) for r_ in rs_])
    m('hub_jobs_success_ratio', 'Share of jobs that finished', [({'agent': r_['agent'], 'kind': r_['kind']}, r_['success']) for r_ in rs_])
    m('hub_issues', 'Number of items needing attention', [({}, len(st['issues']))])
    return '\n'.join(L) + '\n'
