import { AlertTriangle, CheckCircle2, Loader2, RefreshCw } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { api, CollectionInfo, SyncStatus } from "../api";
import { useApp } from "../App";

const INTERVALS = [
  { hours: 12, label: "Every 12 hours" },
  { hours: 24, label: "Every day" },
  { hours: 48, label: "Every 2 days" },
  { hours: 72, label: "Every 3 days" },
  { hours: 168, label: "Every week" },
];

const when = (t: number | null) => (t ? new Date(t * 1000).toLocaleString() : "—");

export default function SyncCard({ loggedIn }: { loggedIn: boolean }) {
  const { toast } = useApp();
  const [sync, setSync] = useState<SyncStatus | null>(null);
  const [collections, setCollections] = useState<CollectionInfo[]>([]);
  const [names, setNames] = useState<Record<string, string>>({});

  const refresh = useCallback(async () => {
    try {
      const [s, c] = await Promise.all([api.syncStatus(), api.collections()]);
      setSync(s);
      setCollections(c.filter((x) => x.from_instagram));
    } catch (e) { toast((e as Error).message, "error"); }
  }, [toast]);

  useEffect(() => { refresh(); }, [refresh]);
  useEffect(() => {  // follow a running sync until it finishes
    if (!sync?.running) return;
    const t = setTimeout(refresh, 2000);
    return () => clearTimeout(t);
  }, [sync, refresh]);

  if (!sync) return null;

  const update = async (body: Parameters<typeof api.updateSync>[0]) => {
    try { setSync(await api.updateSync(body)); } catch (e) { toast((e as Error).message, "error"); }
  };
  const rename = async (from: string) => {
    const to = (names[from] || "").trim();
    if (!to || to === from) return;
    try {
      await api.renameCollection(from, to);
      setNames((n) => ({ ...n, [from]: "" }));
      toast(`Renamed to “${to}”`);
      refresh();
    } catch (e) { toast((e as Error).message, "error"); }
  };
  const r = sync.last_result;

  return (
    <section className="card">
      <h2><RefreshCw size={19} /> Automatic import</h2>
      <p className="muted">
        Checks your Instagram saved posts in the background and adds the new ones, using the login above. It reads
        the newest saves first and stops at posts already in your library, so each check is usually one request.
      </p>

      <label className="toggle">
        <input type="checkbox" checked={sync.enabled} disabled={!loggedIn}
               onChange={(e) => update({ enabled: e.target.checked })} />
        Import new saved posts automatically
      </label>
      <div className="field-grid" style={{ marginTop: 12 }}>
        <div className="field">
          <label>How often</label>
          <select value={sync.interval_hours} onChange={(e) => update({ interval_hours: Number(e.target.value) })}>
            {INTERVALS.map((i) => <option key={i.hours} value={i.hours}>{i.label}</option>)}
            {!INTERVALS.some((i) => i.hours === sync.interval_hours) &&
              <option value={sync.interval_hours}>Every {sync.interval_hours} hours</option>}
          </select>
          <small className="muted">Less often is gentler on your account.</small>
        </div>
        <div className="field">
          <label>After importing</label>
          <label className="toggle">
            <input type="checkbox" checked={sync.auto_analyze} onChange={(e) => update({ auto_analyze: e.target.checked })} />
            Analyse new posts right away
          </label>
        </div>
      </div>

      {sync.last_error ? (
        <div className="status-line bad"><AlertTriangle size={15} /> {sync.last_error}</div>
      ) : sync.last_run ? (
        <div className="status-line ok">
          <CheckCircle2 size={15} />
          Last check {when(sync.last_run)}
          {r && ` · ${r.added} new post${r.added === 1 ? "" : "s"}`}
          {r?.queued ? ` · ${r.queued} queued for analysis` : ""}
        </div>
      ) : null}
      <div className="row gap between" style={{ marginTop: 10 }}>
        <span className="muted small">
          {sync.halted ? "Paused until Instagram is connected again."
            : sync.enabled && sync.next_run ? `Next check around ${when(sync.next_run)}` : "Automatic checks are off."}
        </span>
        <button className="btn btn-sm" disabled={!loggedIn || sync.running}
                onClick={async () => {
                  try { setSync(await api.runSync()); } catch (e) { toast((e as Error).message, "error"); }
                }}>
          {sync.running ? <><Loader2 size={14} className="spin" /> Checking…</> : "Sync now"}
        </button>
      </div>

      {collections.length > 0 && (
        <div className="field" style={{ marginTop: 16 }}>
          <label>Collections found on Instagram</label>
          <small className="muted">
            Instagram doesn't share collection names, so new ones start as “Unnamed collection”. Rename one once and
            the sync uses that name from then on. Importing <code>saved_collections.json</code> from your export
            names them automatically.
          </small>
          {collections.map((c) => (
            <form key={c.name} className="row gap" style={{ marginTop: 8 }}
                  onSubmit={(e) => { e.preventDefault(); rename(c.name); }}>
              <span style={{ minWidth: 0, flex: 1 }}>{c.name} <span className="muted small">({c.reels})</span></span>
              <input value={names[c.name] ?? ""} placeholder="New name"
                     onChange={(e) => setNames((n) => ({ ...n, [c.name]: e.target.value }))} />
              <button className="btn btn-sm" disabled={!(names[c.name] || "").trim()}>Rename</button>
            </form>
          ))}
        </div>
      )}
    </section>
  );
}
