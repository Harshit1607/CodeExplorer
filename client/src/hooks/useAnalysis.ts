import { useState, useCallback, useRef } from 'react';
import { normalizeGithubUrl } from '../lib/githubUrl';
import type { CallGraphSummary } from '../components/CallGraph';

export interface SearchIndexState {
  status: 'idle' | 'building' | 'ready' | 'failed' | 'unavailable';
  searchable: boolean;
  indexed: number;
  total: number;
  error?: string | null;
}

/** Place in line while every analysis slot on the server is busy (null once the analysis runs). */
export interface QueueState {
  position: number;
  waiting: number;
  running: number;
  slots: number;
}

export interface AnalysisState {
  sessionId: string | null;
  repoMeta: any;
  fileTree: any;
  languages: any;
  frameworks: any;
  databases: any;
  dependencies: any;
  /** Totals only: the graph itself is queried from /api/callgraph/{sessionId}/... */
  callGraphSummary: CallGraphSummary | null;
  fileDependencies: any;
  complexity: any;
  architecture: any;
  quickstart: any;
  aiReport: any;
  /** Set when the server starts writing the AI report (it may first wait for the search index). */
  aiReportPending: { waiting_for_index: boolean; max_wait_seconds: number } | null;
  keyFiles: any[];
  entryPoints: any[];
  searchIndex: SearchIndexState;
  queue: QueueState | null;
  warnings: string[];
  progress: number;
  stage: string;
  events: string[];
  status: 'idle' | 'connecting' | 'streaming' | 'complete' | 'error';
  error: string | null;
}

const initialState = (): AnalysisState => ({
  sessionId: null,
  repoMeta: null,
  fileTree: null,
  languages: null,
  frameworks: null,
  databases: null,
  dependencies: null,
  callGraphSummary: null,
  fileDependencies: {},
  complexity: { files: 0, lines: 0, functions: 0, classes: 0, fileList: [] },
  architecture: null,
  quickstart: null,
  aiReport: null,
  aiReportPending: null,
  keyFiles: [],
  entryPoints: [],
  searchIndex: { status: 'idle', searchable: false, indexed: 0, total: 0 },
  queue: null,
  warnings: [],
  progress: 0,
  stage: '',
  events: [],
  status: 'idle',
  error: null,
});

/** Human-readable activity line for the progress log (null = don't log). */
function describe(eventName: string, data: any): string | null {
  switch (eventName) {
    case 'clone_progress':
      return data.total ? `${data.phase} ${Math.round((100 * data.current) / data.total)}%` : data.phase;
    case 'scan_started': return `Found ${data.total_files} source files`;
    case 'file_complexity_batch': return `Analyzed ${data.processed}/${data.total} files`;
    case 'search_index_progress': return `Embedded ${data.indexed}/${data.total} code chunks`;
    case 'search_index_ready': return data.status === 'ready' ? 'Semantic search index ready' : 'Semantic index unavailable';
    case 'warning': return `⚠ ${data.message}`;
    case 'repo_meta': return 'Fetched repository metadata';
    case 'file_tree': return 'Built file tree';
    case 'language_dist': return 'Computed language distribution';
    case 'key_files': return 'Detected key files & entry points';
    case 'framework_detected': return 'Detected frameworks & dependencies';
    case 'file_dependencies': return 'Built file dependency graph';
    case 'call_graph': return 'Built call graph';
    case 'architecture_ready': return 'Generated architecture';
    case 'quickstart_ready': return 'Generated quick start guide';
    case 'ai_report_started':
      return data.waiting_for_index ? 'Writing AI report (waiting for the code index)' : 'Writing AI report';
    case 'ai_report_ready': return 'AI report ready';
    case 'queued': return `Server busy: waiting in line (#${data.position})`;
    case 'shared_run': return 'Joined an analysis of this commit someone else started';
    case 'analysis_complete':
      return data.cached
        ? `Loaded the cached analysis of commit ${String(data.commit || '').slice(0, 7)}`
        : 'Analysis complete';
    default: return null;
  }
}

/**
 * Marks a stored session as started with a GitHub token (never the token itself): reconnecting
 * to it must not start a new, anonymous analysis once the server has forgotten it.
 */
const tokenSessionKey = (repoUrl: string) => `codeexplorer_token_session_${repoUrl}`;

function clearSession(repoUrl: string) {
  sessionStorage.removeItem(`codeexplorer_session_${repoUrl}`);
  sessionStorage.removeItem(tokenSessionKey(repoUrl));
}

/** Forget the remembered repo so a reload after a fatal error doesn't retry it forever. */
function forgetRepo(repoUrl: string) {
  clearSession(repoUrl);
  if (sessionStorage.getItem('codeexplorer_last_repo') === repoUrl) {
    sessionStorage.removeItem('codeexplorer_last_repo');
  }
}

const API_BASE_URL = import.meta.env.VITE_API_URL || 'http://localhost:8000';

/**
 * Start an analysis with a GitHub access token (private repositories) and return its session id.
 * The token goes in a POST body, never in a URL: the stream itself (an EventSource GET, which
 * can't send headers or a body) then only carries the session id.
 */
async function startWithToken(repoUrl: string, githubToken: string, signal: AbortSignal): Promise<string> {
  let resp: Response;
  try {
    resp = await fetch(`${API_BASE_URL}/api/analyze/start`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ repo: repoUrl, github_token: githubToken }),
      signal,
    });
  } catch (err) {
    if (signal.aborted) throw err;
    throw new Error('Could not reach the server. Please try again.');
  }
  const body = await resp.json().catch(() => ({}));
  if (!resp.ok || typeof body.session_id !== 'string') {
    throw new Error(typeof body.detail === 'string' ? body.detail : `Could not start the analysis (HTTP ${resp.status}).`);
  }
  return body.session_id;
}

export function useAnalysis() {
  const [state, setState] = useState<AnalysisState>(initialState);
  const eventSourceRef = useRef<EventSource | null>(null);
  const startRequestRef = useRef<AbortController | null>(null);

  /** Close the stream and abandon a token start request still in flight. */
  const stopCurrent = useCallback(() => {
    startRequestRef.current?.abort();
    startRequestRef.current = null;
    eventSourceRef.current?.close();
  }, []);

  /**
   * Follow an analysis over SSE (starts it, unless the session already exists). With
   * `reconnectOnly` the server never starts one: a missing session is a fatal "expired" error.
   */
  const openStream = useCallback((repoUrl: string, sessionId: string, reconnectOnly = false) => {
    const es = new EventSource(`${API_BASE_URL}/api/analyze/stream?repo=${encodeURIComponent(repoUrl)}&session_id=${sessionId}`
      + (reconnectOnly ? '&reconnect=1' : ''));
    eventSourceRef.current = es;

    es.onopen = () => {
      setState(s => (s.status === 'connecting' ? { ...s, status: 'streaming', stage: 'Connected to server...' } : s));
    };

    es.onmessage = (event) => {
      let msg: any;
      try {
        msg = JSON.parse(event.data);
      } catch (err) {
        console.error('Error parsing SSE:', err, event.data);
        return;
      }
      const { event: eventName, stage, progress, data } = msg;

      setState(s => {
        const line = describe(eventName, data);
        const next: AnalysisState = {
          ...s,
          stage: eventName === 'clone_progress' && data.phase ? `${stage}: ${data.phase}`
            : eventName === 'queued' ? `Waiting in line: #${data.position}` : stage,
          progress: Math.max(s.progress, progress ?? 0),
          events: line ? [line, ...s.events].slice(0, 50) : s.events,
          // Any later event means the analysis has left the line.
          queue: eventName === 'queued' ? data : null,
        };

        switch (eventName) {
          case 'repo_meta':
            next.repoMeta = data;
            break;
          case 'file_tree':
            next.fileTree = data;
            break;
          case 'key_files':
            next.keyFiles = data.key_files || data;
            next.entryPoints = data.entry_points || [];
            break;
          case 'language_dist':
            next.languages = data;
            break;
          case 'framework_detected':
            next.frameworks = data.frameworks;
            next.databases = data.databases;
            if (data.dependencies) next.dependencies = data.dependencies;
            break;
          case 'file_complexity_batch': {
            const files: any[] = data.files || [];
            next.complexity = {
              files: s.complexity.files + files.length,
              lines: s.complexity.lines + files.reduce((n, f) => n + (f.lines || 0), 0),
              functions: s.complexity.functions + files.reduce((n, f) => n + (f.functions?.length || 0), 0),
              classes: s.complexity.classes + files.reduce((n, f) => n + (f.classes?.length || 0), 0),
              fileList: [...(s.complexity.fileList || []), ...files],
            };
            break;
          }
          case 'file_dependencies':
            next.fileDependencies = data;
            break;
          case 'call_graph':
            next.callGraphSummary = data;
            break;
          case 'architecture_ready':
            next.architecture = data;
            break;
          case 'quickstart_ready':
            next.quickstart = data;
            break;
          case 'ai_report_started':
            next.aiReportPending = data;
            break;
          case 'ai_report_ready':
            next.aiReport = data;
            break;
          case 'search_index_progress':
            next.searchIndex = {
              status: 'building',
              searchable: !!data.searchable,
              indexed: data.indexed || 0,
              total: data.total || 0,
            };
            break;
          case 'search_index_ready':
            next.searchIndex = {
              status: data.status,
              searchable: !!data.searchable,
              indexed: data.indexed_chunks || 0,
              total: data.total_chunks || 0,
              error: data.error,
            };
            break;
          case 'warning':
            next.warnings = [...s.warnings, data.message];
            break;
          case 'analysis_complete':
            next.status = 'complete';
            next.stage = 'Analysis Complete';
            es.close();
            break;
          case 'error':
            // Only fatal errors end the analysis; everything else arrives as `warning`.
            if (s.status !== 'complete') {
              next.error = data.message;
              next.status = 'error';
              es.close();
              forgetRepo(repoUrl);
            }
            break;
        }
        return next;
      });
    };

    es.onerror = (err) => {
      if (es.readyState === EventSource.CLOSED) {
        console.error('SSE Connection Closed:', err);
        setState(s => {
          if (s.status === 'complete' || s.status === 'error') return s;
          forgetRepo(repoUrl);
          return { ...s, status: 'error', error: 'Connection to server lost. Please try again.' };
        });
      } else if (es.readyState === EventSource.CONNECTING) {
        // EventSource reconnects automatically; the server replays history for this session.
        // Reset to avoid double-applying replayed incremental events.
        console.warn('SSE Reconnecting...');
        setState(s => (s.status === 'complete' || s.status === 'error')
          ? s
          : { ...initialState(), sessionId: s.sessionId, stage: 'Reconnecting...', status: 'connecting' });
      }
    };
  }, []);

  /**
   * Start (or reconnect to) an analysis. With `githubToken` (private repositories) a fresh
   * analysis is always started; the token is only sent in that one POST and never stored here.
   */
  const startAnalysis = useCallback((rawRepoUrl: string, forceNew = false, githubToken?: string) => {
    stopCurrent();
    // One session per repository: `…/repo`, `…/repo/`, `…/repo.git` etc. share the same key.
    const repoUrl = normalizeGithubUrl(rawRepoUrl) ?? rawRepoUrl.trim();

    if (forceNew || githubToken) {
      clearSession(repoUrl);
    }
    if (githubToken) {
      // A reload before the session exists returns to the form, never to an anonymous start.
      sessionStorage.removeItem('codeexplorer_last_repo');
      setState({ ...initialState(), stage: 'Connecting...', status: 'connecting' });
      const controller = new AbortController();
      startRequestRef.current = controller;
      startWithToken(repoUrl, githubToken, controller.signal)
        .then(sessionId => {
          if (controller.signal.aborted) return;
          startRequestRef.current = null;
          // Reconnects (reloads, EventSource retries) only follow this session: once the server has
          // forgotten it, the analysis must be started again with the token, never anonymously.
          sessionStorage.setItem(`codeexplorer_session_${repoUrl}`, sessionId);
          sessionStorage.setItem(tokenSessionKey(repoUrl), '1');
          sessionStorage.setItem('codeexplorer_last_repo', repoUrl);
          setState(s => ({ ...s, sessionId }));
          openStream(repoUrl, sessionId, true);
        })
        .catch((err: Error) => {
          if (controller.signal.aborted) return;
          startRequestRef.current = null;
          forgetRepo(repoUrl);
          setState(s => ({ ...s, status: 'error', error: err.message }));
        });
      return;
    }

    sessionStorage.setItem('codeexplorer_last_repo', repoUrl);
    let sessionId = sessionStorage.getItem(`codeexplorer_session_${repoUrl}`);
    const reconnectOnly = sessionId !== null && sessionStorage.getItem(tokenSessionKey(repoUrl)) !== null;
    if (!sessionId) {
      sessionId = crypto.randomUUID
        ? crypto.randomUUID()
        : '10000000-1000-4000-8000-100000000000'.replace(/[018]/g, c =>
            (Number(c) ^ (crypto.getRandomValues(new Uint8Array(1))[0] & (15 >> (Number(c) / 4)))).toString(16));
      sessionStorage.setItem(`codeexplorer_session_${repoUrl}`, sessionId);
    }

    setState({ ...initialState(), sessionId, stage: 'Connecting...', status: 'connecting' });
    openStream(repoUrl, sessionId, reconnectOnly);
  }, [stopCurrent, openStream]);

  const cancelAnalysis = useCallback(() => {
    if (eventSourceRef.current || startRequestRef.current) {
      stopCurrent();
      setState(s => ({ ...s, status: 'idle', stage: 'Cancelled' }));
    }
  }, [stopCurrent]);

  const resetAnalysis = useCallback(() => {
    stopCurrent();
    const lastRepo = sessionStorage.getItem('codeexplorer_last_repo');
    if (lastRepo) {
      clearSession(lastRepo);
      sessionStorage.removeItem('codeexplorer_last_repo');
    }
    setState(s => ({ ...s, status: 'idle', stage: '', error: null, progress: 0 }));
  }, [stopCurrent]);

  return { state, startAnalysis, cancelAnalysis, resetAnalysis };
}
