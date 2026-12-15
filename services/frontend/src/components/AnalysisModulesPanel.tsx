import { useEffect, useState } from "react";
import {
  fetchAnalysisModules,
  updateAnalysisModuleSubscription,
  type AnalysisModuleSubscription,
  type AnalysisSubscriptionConfig,
} from "@/lib/api";

interface Props {
  organizationId: string;
  canManage: boolean;
}

const normalizedConfig = (
  module: AnalysisModuleSubscription,
): AnalysisSubscriptionConfig => ({
  schedule: {
    enabled: module.config.schedule?.enabled ?? false,
    cadence_minutes: module.config.schedule?.cadence_minutes ?? 60,
  },
  watchlist: {
    mode: module.config.watchlist?.mode ?? "all",
    tickers: module.config.watchlist?.tickers ?? [],
  },
  asset_types: module.config.asset_types ?? [],
  horizons: module.config.horizons ?? [],
  thresholds: module.config.thresholds ?? {},
});

export default function AnalysisModulesPanel({
  organizationId,
  canManage,
}: Props) {
  const [modules, setModules] = useState<AnalysisModuleSubscription[]>([]);
  const [drafts, setDrafts] = useState<Record<string, AnalysisSubscriptionConfig>>({});
  const [tickerInputs, setTickerInputs] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const load = async () => {
    setLoading(true);
    setMessage(null);
    try {
      const catalog = await fetchAnalysisModules();
      setModules(catalog);
      setDrafts(
        Object.fromEntries(
          catalog.map((module) => [module.module_key, normalizedConfig(module)]),
        ),
      );
      setTickerInputs(
        Object.fromEntries(
          catalog.map((module) => [
            module.module_key,
            normalizedConfig(module).watchlist.tickers.join(", "),
          ]),
        ),
      );
    } catch {
      setMessage("Unable to load analysis subscriptions.");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void load();
  }, [organizationId]);

  const updateDraft = (
    moduleKey: string,
    update: (current: AnalysisSubscriptionConfig) => AnalysisSubscriptionConfig,
  ) => {
    setDrafts((current) => ({
      ...current,
      [moduleKey]: update(current[moduleKey]),
    }));
  };

  const save = async (module: AnalysisModuleSubscription, enabled: boolean) => {
    const config = drafts[module.module_key];
    if (!config) return;
    setBusy(module.module_key);
    setMessage(null);
    try {
      await updateAnalysisModuleSubscription(module.module_key, {
        enabled,
        module_version: module.module_version,
        config,
      });
      await load();
      setMessage(`${module.display_name} subscription saved.`);
    } catch {
      setMessage(`Unable to save ${module.display_name}. Check its scope and limits.`);
    } finally {
      setBusy(null);
    }
  };

  const setWatchlistMode = (
    moduleKey: string,
    mode: "all" | "tickers",
  ) => {
    if (mode === "all") {
      setTickerInputs((current) => ({ ...current, [moduleKey]: "" }));
    }
    updateDraft(moduleKey, (current) => ({
      ...current,
      watchlist: {
        mode,
        tickers: mode === "all" ? [] : current.watchlist.tickers,
      },
    }));
  };

  if (loading) {
    return <div className="surface-card p-5 text-sm text-[var(--muted-foreground)]">Loading analysis modules…</div>;
  }

  return (
    <div className="space-y-4">
      <div className="surface-card p-4 sm:p-5">
        <div className="section-kicker">Analysis catalog</div>
        <h3 className="mt-1 text-base font-semibold">Subscriptions</h3>
        <p className="mt-1 text-xs text-[var(--muted-foreground)]">
          Choose which permitted analysis modules run for this workspace. Notification routing stays separate.
        </p>
        {message && (
          <div className="mt-3 rounded border border-[var(--border-subtle)] bg-[var(--background)] p-2 text-xs">
            {message}
          </div>
        )}
      </div>

      {modules.map((module) => {
        const config = drafts[module.module_key] ?? normalizedConfig(module);
        const selectedTickers = tickerInputs[module.module_key]
          ?? config.watchlist.tickers.join(", ");
        return (
          <section key={module.module_key} className="surface-card p-4 sm:p-5">
            <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
              <div>
                <div className="flex flex-wrap items-center gap-2">
                  <h4 className="font-semibold">{module.display_name}</h4>
                  <span className="status-chip">v{module.module_version}</span>
                  <span className={`status-chip ${module.enabled ? "text-green-400" : "text-[var(--muted-foreground)]"}`}>
                    {module.enabled ? "Enabled" : "Disabled"}
                  </span>
                </div>
                <p className="mt-1 max-w-3xl text-xs text-[var(--muted-foreground)]">
                  {module.description}
                </p>
                <p className="mt-2 text-[11px] text-[var(--muted-foreground)]">
                  {module.next_run_at
                    ? `Next job: ${new Date(module.next_run_at).toLocaleString()}`
                    : "No scheduled job"}
                  {" · "}Selection revision {module.selection_revision}
                </p>
              </div>
              <button
                type="button"
                disabled={!canManage || busy === module.module_key}
                onClick={() => void save(module, !module.enabled)}
                className={`rounded px-3 py-1.5 text-xs font-medium disabled:opacity-50 ${
                  module.enabled
                    ? "bg-red-600/20 text-red-300"
                    : "bg-[var(--primary)] text-[var(--primary-foreground)]"
                }`}
              >
                {module.enabled ? "Disable" : "Enable"}
              </button>
            </div>

            <div className="mt-4 grid gap-4 lg:grid-cols-2">
              <div className="rounded border border-[var(--border-subtle)] bg-[var(--background)] p-3">
                <label className="flex items-center justify-between gap-3 text-xs font-medium">
                  Schedule analysis jobs
                  <input
                    type="checkbox"
                    checked={config.schedule.enabled}
                    disabled={!canManage}
                    onChange={(event) => updateDraft(module.module_key, (current) => ({
                      ...current,
                      schedule: { ...current.schedule, enabled: event.target.checked },
                    }))}
                  />
                </label>
                <label className="mt-3 block text-xs text-[var(--muted-foreground)]">
                  Cadence
                  <select
                    value={config.schedule.cadence_minutes}
                    disabled={!canManage || !config.schedule.enabled}
                    onChange={(event) => updateDraft(module.module_key, (current) => ({
                      ...current,
                      schedule: {
                        ...current.schedule,
                        cadence_minutes: Number(event.target.value),
                      },
                    }))}
                    className="mt-1 w-full rounded border bg-[var(--input)] px-2 py-1.5 text-sm"
                  >
                    <option value={15}>Every 15 minutes</option>
                    <option value={30}>Every 30 minutes</option>
                    <option value={60}>Every hour</option>
                    <option value={240}>Every 4 hours</option>
                    <option value={1440}>Daily</option>
                    <option value={10080}>Weekly</option>
                  </select>
                </label>
              </div>

              <div className="rounded border border-[var(--border-subtle)] bg-[var(--background)] p-3">
                <label className="block text-xs text-[var(--muted-foreground)]">
                  Watchlist scope
                  <select
                    value={config.watchlist.mode}
                    disabled={!canManage}
                    onChange={(event) => setWatchlistMode(
                      module.module_key,
                      event.target.value as "all" | "tickers",
                    )}
                    className="mt-1 w-full rounded border bg-[var(--input)] px-2 py-1.5 text-sm"
                  >
                    <option value="all">Entire workspace watchlist</option>
                    <option value="tickers">Selected tickers only</option>
                  </select>
                </label>
                {config.watchlist.mode === "tickers" && (
                  <label className="mt-3 block text-xs text-[var(--muted-foreground)]">
                    Tickers
                    <input
                      value={selectedTickers}
                      disabled={!canManage}
                      placeholder="AAPL, BTC"
                      onChange={(event) => {
                        const value = event.target.value;
                        setTickerInputs((current) => ({
                          ...current,
                          [module.module_key]: value,
                        }));
                        updateDraft(module.module_key, (current) => ({
                          ...current,
                          watchlist: {
                            ...current.watchlist,
                            tickers: value
                              .split(",")
                              .map((ticker) => ticker.trim().toUpperCase())
                              .filter(Boolean),
                          },
                        }));
                      }}
                      className="mt-1 w-full rounded border bg-[var(--input)] px-2 py-1.5 text-sm"
                    />
                  </label>
                )}
              </div>
            </div>

            <div className="mt-4 grid gap-4 lg:grid-cols-2">
              {([
                ["Asset classes", "asset_types", module.supported_asset_types],
                ["Horizons", "horizons", module.supported_horizons],
              ] as const).map(([label, field, options]) => (
                <fieldset key={field} className="rounded border border-[var(--border-subtle)] p-3">
                  <legend className="px-1 text-xs font-medium">{label}</legend>
                  <div className="flex flex-wrap gap-3">
                    {options.map((option) => (
                      <label key={option} className="flex items-center gap-1.5 text-xs capitalize">
                        <input
                          type="checkbox"
                          disabled={!canManage}
                          checked={config[field].includes(option)}
                          onChange={(event) => updateDraft(module.module_key, (current) => ({
                            ...current,
                            [field]: event.target.checked
                              ? [...current[field], option]
                              : current[field].filter((value) => value !== option),
                          }))}
                        />
                        {option}
                      </label>
                    ))}
                  </div>
                  <p className="mt-2 text-[10px] text-[var(--muted-foreground)]">
                    Leave all unchecked to allow every supported option.
                  </p>
                </fieldset>
              ))}
            </div>

            <div className="mt-4 flex flex-col gap-3 rounded border border-[var(--border-subtle)] p-3 sm:flex-row sm:items-end sm:justify-between">
              <label className="block text-xs text-[var(--muted-foreground)]">
                Minimum score threshold (optional)
                <input
                  type="number"
                  min={0}
                  max={100}
                  value={config.thresholds.minimum_score ?? ""}
                  disabled={!canManage}
                  onChange={(event) => updateDraft(module.module_key, (current) => {
                    const thresholds = { ...current.thresholds };
                    if (event.target.value === "") {
                      delete thresholds.minimum_score;
                    } else {
                      thresholds.minimum_score = Number(event.target.value);
                    }
                    return { ...current, thresholds };
                  })}
                  className="mt-1 w-48 rounded border bg-[var(--input)] px-2 py-1.5 text-sm"
                />
              </label>
              <button
                type="button"
                disabled={!canManage || busy === module.module_key}
                onClick={() => void save(module, module.enabled)}
                className="rounded bg-[var(--secondary)] px-3 py-1.5 text-xs font-medium disabled:opacity-50"
              >
                Save subscription
              </button>
            </div>
          </section>
        );
      })}

      {modules.length === 0 && (
        <div className="surface-card p-5 text-sm text-[var(--muted-foreground)]">
          No analysis modules are permitted for this workspace.
        </div>
      )}
    </div>
  );
}
