import { useEffect, useState } from "react";
import {
  apiErrorMessage,
  createNotificationRoutingRule,
  deleteNotificationRoutingRule,
  fetchNotificationDestinations,
  fetchNotificationRouting,
  previewNotificationRouting,
  updateNotificationRoutingPolicy,
  updateNotificationRoutingRule,
  type NotificationDestination,
  type NotificationRoutingConditions,
  type NotificationRoutingPolicy,
  type NotificationRoutingPreview,
  type NotificationRoutingRule,
} from "@/lib/api";

const emptyConditionInputs = (): Record<
  keyof NotificationRoutingConditions,
  string
> => ({
  event_types: "",
  analysis_modules: "",
  severities: "",
  tickers: "",
  tags: "",
  strategies: "",
  horizons: "",
});

const selectorFields: Array<{
  key: keyof NotificationRoutingConditions;
  label: string;
  placeholder: string;
}> = [
  { key: "event_types", label: "Event types", placeholder: "analysis.recommendation.v1" },
  { key: "analysis_modules", label: "Analysis modules", placeholder: "current-signal-analysis" },
  { key: "severities", label: "Severities", placeholder: "warning, critical" },
  { key: "tickers", label: "Tickers", placeholder: "BTC, AAPL" },
  { key: "tags", label: "Tags", placeholder: "portfolio, ranked" },
  { key: "strategies", label: "Strategies", placeholder: "trend" },
  { key: "horizons", label: "Horizons", placeholder: "intraday, long-term" },
];

const csv = (values: string[]) => values.join(", ");
const parseCsv = (value: string) =>
  Array.from(new Set(value.split(",").map((item) => item.trim()).filter(Boolean)));
const localDateTimeValue = (instant: Date) =>
  new Date(
    instant.getTime() - instant.getTimezoneOffset() * 60_000,
  ).toISOString().slice(0, 16);

const defaultPolicy = (): NotificationRoutingPolicy => ({
  tenant_id: "",
  user_key: "",
  unmatched_behavior: "drop",
  default_destination_ids: [],
  timezone: "UTC",
  quiet_hours_start: null,
  quiet_hours_end: null,
  critical_bypass_quiet_hours: true,
  cooldown_seconds: 0,
  deduplication_window_seconds: 300,
  created_at: null,
  updated_at: null,
});

interface NotificationRoutingPanelProps {
  canManage: boolean;
}

export default function NotificationRoutingPanel({
  canManage,
}: NotificationRoutingPanelProps) {
  const [destinations, setDestinations] = useState<NotificationDestination[]>([]);
  const [rules, setRules] = useState<NotificationRoutingRule[]>([]);
  const [policy, setPolicy] = useState<NotificationRoutingPolicy>(defaultPolicy);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState<{ type: "success" | "error"; text: string } | null>(null);
  const [showRule, setShowRule] = useState(false);
  const [ruleName, setRuleName] = useState("");
  const [editingRuleId, setEditingRuleId] = useState<string | null>(null);
  const [priority, setPriority] = useState("10");
  const [conditionInputs, setConditionInputs] = useState(emptyConditionInputs);
  const [ruleDestinationIds, setRuleDestinationIds] = useState<string[]>([]);
  const [ruleCooldown, setRuleCooldown] = useState("");
  const [ruleDeduplication, setRuleDeduplication] = useState("");
  const [previewEvent, setPreviewEvent] = useState({
    event_type: "analysis.recommendation.generated",
    analysis_module: "current-signal-analysis",
    severity: "info",
    ticker: "",
    tags: "",
    strategy: "",
    horizon: "intraday",
    occurred_at: localDateTimeValue(new Date()),
  });
  const [preview, setPreview] = useState<NotificationRoutingPreview | null>(null);

  const load = async () => {
    setLoading(true);
    try {
      const [routing, configuredDestinations] = await Promise.all([
        fetchNotificationRouting(),
        fetchNotificationDestinations(),
      ]);
      setPolicy(routing.policy);
      setRules(routing.rules);
      setDestinations(configuredDestinations);
    } catch (error) {
      setMessage({
        type: "error",
        text: apiErrorMessage(error, "Unable to load notification routing."),
      });
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void load();
    const refreshDestinations = () => {
      void fetchNotificationDestinations()
        .then((nextDestinations) => {
          const availableIds = new Set(
            nextDestinations.map((destination) => destination.id),
          );
          setDestinations(nextDestinations);
          setPolicy((current) => ({
            ...current,
            default_destination_ids: current.default_destination_ids.filter(
              (id) => availableIds.has(id),
            ),
          }));
          setRuleDestinationIds((current) =>
            current.filter((id) => availableIds.has(id)),
          );
          setRules((current) => current.map((rule) => ({
            ...rule,
            destination_ids: rule.destination_ids.filter(
              (id) => availableIds.has(id),
            ),
          })));
        })
        .catch((error) => setMessage({
          type: "error",
          text: apiErrorMessage(
            error,
            "Unable to refresh notification destinations.",
          ),
        }));
    };
    window.addEventListener(
      "notification-destinations-changed",
      refreshDestinations,
    );
    return () => window.removeEventListener(
      "notification-destinations-changed",
      refreshDestinations,
    );
  }, []);

  const toggleDestination = (
    current: string[],
    destinationId: string,
    setter: (next: string[]) => void,
  ) => {
    setter(
      current.includes(destinationId)
        ? current.filter((id) => id !== destinationId)
        : [...current, destinationId],
    );
  };

  const resetRuleForm = () => {
    setRuleName("");
    setEditingRuleId(null);
    setPriority("10");
    setConditionInputs(emptyConditionInputs());
    setRuleDestinationIds([]);
    setRuleCooldown("");
    setRuleDeduplication("");
  };

  const savePolicy = async () => {
    setSaving(true);
    setMessage(null);
    try {
      await updateNotificationRoutingPolicy({
        unmatched_behavior: policy.unmatched_behavior,
        default_destination_ids: policy.default_destination_ids,
        timezone: policy.timezone,
        quiet_hours_start: policy.quiet_hours_start || null,
        quiet_hours_end: policy.quiet_hours_end || null,
        critical_bypass_quiet_hours: policy.critical_bypass_quiet_hours,
        cooldown_seconds: policy.cooldown_seconds,
        deduplication_window_seconds: policy.deduplication_window_seconds,
      });
      await load();
      setMessage({ type: "success", text: "Routing policy saved." });
    } catch (error) {
      setMessage({
        type: "error",
        text: apiErrorMessage(error, "Unable to save routing policy."),
      });
    } finally {
      setSaving(false);
    }
  };

  const createRule = async () => {
    setSaving(true);
    setMessage(null);
    try {
      const input = {
        name: ruleName,
        priority: Number(priority),
        conditions: Object.fromEntries(
          selectorFields.map((field) => [
            field.key,
            parseCsv(conditionInputs[field.key]),
          ]),
        ) as unknown as NotificationRoutingConditions,
        destination_ids: ruleDestinationIds,
        cooldown_seconds: ruleCooldown === "" ? null : Number(ruleCooldown),
        deduplication_window_seconds:
          ruleDeduplication === "" ? null : Number(ruleDeduplication),
      };
      if (editingRuleId) {
        await updateNotificationRoutingRule(editingRuleId, input);
      } else {
        await createNotificationRoutingRule(input);
      }
      resetRuleForm();
      setShowRule(false);
      await load();
      setMessage({ type: "success", text: "Routing rule saved." });
    } catch (error) {
      setMessage({
        type: "error",
        text: apiErrorMessage(error, "Unable to save routing rule."),
      });
    } finally {
      setSaving(false);
    }
  };

  const runPreview = async () => {
    setSaving(true);
    setMessage(null);
    try {
      setPreview(await previewNotificationRouting({
        event_type: previewEvent.event_type,
        analysis_module: previewEvent.analysis_module || undefined,
        severity: previewEvent.severity,
        ticker: previewEvent.ticker || undefined,
        tags: parseCsv(previewEvent.tags),
        strategy: previewEvent.strategy || undefined,
        horizon: previewEvent.horizon || undefined,
        occurred_at: previewEvent.occurred_at
          ? new Date(previewEvent.occurred_at).toISOString()
          : undefined,
      }));
    } catch (error) {
      setMessage({
        type: "error",
        text: apiErrorMessage(error, "Unable to preview routing."),
      });
    } finally {
      setSaving(false);
    }
  };

  const editRule = (rule: NotificationRoutingRule) => {
    setEditingRuleId(rule.id);
    setRuleName(rule.name);
    setPriority(String(rule.priority));
    setConditionInputs(
      Object.fromEntries(
        selectorFields.map((field) => [
          field.key,
          csv(rule.conditions[field.key]),
        ]),
      ) as Record<keyof NotificationRoutingConditions, string>,
    );
    setRuleDestinationIds(rule.destination_ids);
    setRuleCooldown(
      rule.cooldown_seconds === null ? "" : String(rule.cooldown_seconds),
    );
    setRuleDeduplication(
      rule.deduplication_window_seconds === null
        ? ""
        : String(rule.deduplication_window_seconds),
    );
    setShowRule(true);
  };

  return (
    <div className="mt-6 border-t border-[var(--border)] pt-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 className="text-sm font-medium">Workspace notification routing</h3>
          <p className="mt-1 text-xs text-[var(--muted-foreground)]">
            The first matching rule wins. Unmatched events never broadcast globally.
          </p>
        </div>
        {canManage && (
          <button
            className="rounded bg-[var(--primary)] px-3 py-1.5 text-xs font-medium text-[var(--primary-foreground)]"
            onClick={() => {
              if (showRule) {
                resetRuleForm();
              }
              setShowRule((visible) => !visible);
            }}
            type="button"
          >
            {showRule ? "Cancel" : "Add routing rule"}
          </button>
        )}
      </div>

      {message && (
        <div className={`mt-3 rounded border p-2 text-xs ${
          message.type === "success"
            ? "border-green-600 bg-green-600/10 text-green-400"
            : "border-red-600 bg-red-600/10 text-red-400"
        }`}>
          {message.text}
        </div>
      )}

      {loading ? (
        <div className="mt-3 text-sm text-[var(--muted-foreground)]">Loading routing rules...</div>
      ) : (
        <>
          <div className="mt-3 space-y-3 rounded border p-3">
            <h4 className="text-xs font-semibold uppercase tracking-wide">Default and quiet-hours policy</h4>
            <div className="grid gap-3 sm:grid-cols-3">
              <label className="text-xs font-medium">
                Unmatched events
                <select
                  className="mt-1 w-full rounded border bg-[var(--input)] px-2 py-1.5"
                  disabled={!canManage}
                  onChange={(event) => setPolicy({
                    ...policy,
                    unmatched_behavior: event.target.value as NotificationRoutingPolicy["unmatched_behavior"],
                  })}
                  value={policy.unmatched_behavior}
                >
                  <option value="drop">Drop safely</option>
                  <option value="default_destinations">Use selected defaults</option>
                </select>
              </label>
              <label className="text-xs font-medium">
                IANA timezone
                <input
                  className="mt-1 w-full rounded border bg-[var(--input)] px-2 py-1.5"
                  disabled={!canManage}
                  onChange={(event) => setPolicy({ ...policy, timezone: event.target.value })}
                  value={policy.timezone}
                />
              </label>
              <label className="flex items-end gap-2 pb-1.5 text-xs">
                <input
                  checked={policy.critical_bypass_quiet_hours}
                  disabled={!canManage}
                  onChange={(event) => setPolicy({
                    ...policy,
                    critical_bypass_quiet_hours: event.target.checked,
                  })}
                  type="checkbox"
                />
                Critical events bypass quiet hours
              </label>
              <label className="text-xs font-medium">
                Quiet start
                <input
                  className="mt-1 w-full rounded border bg-[var(--input)] px-2 py-1.5"
                  disabled={!canManage}
                  onChange={(event) => setPolicy({
                    ...policy,
                    quiet_hours_start: event.target.value || null,
                  })}
                  type="time"
                  value={policy.quiet_hours_start ?? ""}
                />
              </label>
              <label className="text-xs font-medium">
                Quiet end
                <input
                  className="mt-1 w-full rounded border bg-[var(--input)] px-2 py-1.5"
                  disabled={!canManage}
                  onChange={(event) => setPolicy({
                    ...policy,
                    quiet_hours_end: event.target.value || null,
                  })}
                  type="time"
                  value={policy.quiet_hours_end ?? ""}
                />
              </label>
              <div className="grid grid-cols-2 gap-2">
                <label className="text-xs font-medium">
                  Cooldown (s)
                  <input
                    className="mt-1 w-full rounded border bg-[var(--input)] px-2 py-1.5"
                    disabled={!canManage}
                    min="0"
                    onChange={(event) => setPolicy({
                      ...policy,
                      cooldown_seconds: Number(event.target.value),
                    })}
                    type="number"
                    value={policy.cooldown_seconds}
                  />
                </label>
                <label className="text-xs font-medium">
                  Dedupe (s)
                  <input
                    className="mt-1 w-full rounded border bg-[var(--input)] px-2 py-1.5"
                    disabled={!canManage}
                    min="0"
                    onChange={(event) => setPolicy({
                      ...policy,
                      deduplication_window_seconds: Number(event.target.value),
                    })}
                    type="number"
                    value={policy.deduplication_window_seconds}
                  />
                </label>
              </div>
            </div>
            {policy.unmatched_behavior === "default_destinations" && (
              <DestinationChecks
                destinations={destinations}
                disabled={!canManage}
                selected={policy.default_destination_ids}
                onToggle={(id) => toggleDestination(
                  policy.default_destination_ids,
                  id,
                  (next) => setPolicy({ ...policy, default_destination_ids: next }),
                )}
                title="Default destinations"
              />
            )}
            {canManage && (
              <div className="flex justify-end">
                <button
                  className="rounded bg-[var(--primary)] px-3 py-1.5 text-xs font-medium text-[var(--primary-foreground)] disabled:opacity-50"
                  disabled={saving}
                  onClick={() => void savePolicy()}
                  type="button"
                >
                  Save policy
                </button>
              </div>
            )}
          </div>

          {showRule && canManage && (
            <div className="mt-3 space-y-3 rounded border p-3">
              <div className="grid gap-3 sm:grid-cols-2">
                <label className="text-xs font-medium">
                  Rule name
                  <input
                    aria-label="Routing rule name"
                    className="mt-1 w-full rounded border bg-[var(--input)] px-2 py-1.5"
                    onChange={(event) => setRuleName(event.target.value)}
                    value={ruleName}
                  />
                </label>
                <label className="text-xs font-medium">
                  Priority (lower runs first)
                  <input
                    aria-label="Routing rule priority"
                    className="mt-1 w-full rounded border bg-[var(--input)] px-2 py-1.5"
                    min="0"
                    onChange={(event) => setPriority(event.target.value)}
                    type="number"
                    value={priority}
                  />
                </label>
                {selectorFields.map((field) => (
                  <label className="text-xs font-medium" key={field.key}>
                    {field.label}
                    <input
                      className="mt-1 w-full rounded border bg-[var(--input)] px-2 py-1.5"
                      onChange={(event) => setConditionInputs({
                        ...conditionInputs,
                        [field.key]: event.target.value,
                      })}
                      placeholder={field.placeholder}
                      value={conditionInputs[field.key]}
                    />
                  </label>
                ))}
                <label className="text-xs font-medium">
                  Rule cooldown (optional)
                  <input
                    className="mt-1 w-full rounded border bg-[var(--input)] px-2 py-1.5"
                    min="0"
                    onChange={(event) => setRuleCooldown(event.target.value)}
                    type="number"
                    value={ruleCooldown}
                  />
                </label>
                <label className="text-xs font-medium">
                  Rule dedupe window (optional)
                  <input
                    className="mt-1 w-full rounded border bg-[var(--input)] px-2 py-1.5"
                    min="0"
                    onChange={(event) => setRuleDeduplication(event.target.value)}
                    type="number"
                    value={ruleDeduplication}
                  />
                </label>
              </div>
              <DestinationChecks
                destinations={destinations}
                selected={ruleDestinationIds}
                onToggle={(id) => toggleDestination(
                  ruleDestinationIds,
                  id,
                  setRuleDestinationIds,
                )}
                title="Route to"
              />
              <div className="flex justify-end">
                <button
                  className="rounded bg-[var(--primary)] px-3 py-1.5 text-xs font-medium text-[var(--primary-foreground)] disabled:opacity-50"
                  disabled={
                    saving
                    || !ruleName.trim()
                    || ruleDestinationIds.length === 0
                    || priority === ""
                  }
                  onClick={() => void createRule()}
                  type="button"
                >
                  {editingRuleId ? "Update rule" : "Save rule"}
                </button>
              </div>
            </div>
          )}

          <div className="mt-3 space-y-2">
            {rules.length === 0 ? (
              <div className="rounded border border-dashed p-3 text-sm text-[var(--muted-foreground)]">
                No routing rules are configured.
              </div>
            ) : rules.map((rule) => (
              <div className="rounded border p-3" key={rule.id}>
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div>
                    <div className="text-sm font-medium">
                      {rule.priority}. {rule.name}
                    </div>
                    <div className="mt-1 text-xs text-[var(--muted-foreground)]">
                      {selectorFields
                        .filter((field) => rule.conditions[field.key].length > 0)
                        .map((field) => `${field.label}: ${csv(rule.conditions[field.key])}`)
                        .join(" · ") || "Matches every event"}
                    </div>
                    <div className="mt-1 text-xs text-[var(--muted-foreground)]">
                      Destinations: {rule.destination_ids
                        .map((id) => destinations.find((item) => item.id === id)?.name ?? id)
                        .join(", ")}
                    </div>
                  </div>
                  {canManage && (
                    <div className="flex gap-2">
                      <button
                        className="rounded border px-2 py-1 text-xs"
                        onClick={() => editRule(rule)}
                        type="button"
                      >
                        Edit
                      </button>
                      <button
                        className="rounded border px-2 py-1 text-xs"
                        onClick={() => void (async () => {
                          await updateNotificationRoutingRule(rule.id, { enabled: !rule.enabled });
                          await load();
                        })()}
                        type="button"
                      >
                        {rule.enabled ? "Disable" : "Enable"}
                      </button>
                      <button
                        className="rounded border border-red-700 px-2 py-1 text-xs text-red-400"
                        onClick={() => void (async () => {
                          await deleteNotificationRoutingRule(rule.id);
                          await load();
                        })()}
                        type="button"
                      >
                        Delete
                      </button>
                    </div>
                  )}
                </div>
              </div>
            ))}
          </div>

          <div className="mt-4 space-y-3 rounded border p-3">
            <div>
              <h4 className="text-sm font-medium">Preview an event</h4>
              <p className="mt-1 text-xs text-[var(--muted-foreground)]">
                Preview explains precedence, quiet hours, destinations, cooldown, and deduplication without sending.
              </p>
            </div>
            <div className="grid gap-3 sm:grid-cols-4">
              {Object.entries(previewEvent).map(([key, value]) => (
                <label className="text-xs font-medium" key={key}>
                  {key.split("_").join(" ")}
                  <input
                    aria-label={`Preview ${key.split("_").join(" ")}`}
                    className="mt-1 w-full rounded border bg-[var(--input)] px-2 py-1.5"
                    onChange={(event) => setPreviewEvent({
                      ...previewEvent,
                      [key]: event.target.value,
                    })}
                    type={key === "occurred_at" ? "datetime-local" : "text"}
                    value={value}
                  />
                </label>
              ))}
            </div>
            <button
              className="rounded bg-[var(--primary)] px-3 py-1.5 text-xs font-medium text-[var(--primary-foreground)] disabled:opacity-50"
              disabled={saving || !previewEvent.event_type.trim()}
              onClick={() => void runPreview()}
              type="button"
            >
              Preview routing
            </button>
            {preview && (
              <div className="rounded bg-[var(--muted)]/40 p-3 text-xs">
                <div className="font-semibold uppercase">{preview.outcome}</div>
                <div className="mt-1">{preview.reason}</div>
                <div className="mt-1">
                  Destinations: {preview.destinations.map((item) => item.name).join(", ") || "none"}
                </div>
                <div className="mt-1">
                  Cooldown {preview.cooldown_seconds}s · Dedupe {preview.deduplication_window_seconds}s
                </div>
                <ul className="mt-2 list-disc space-y-1 pl-4">
                  {preview.explanations.map((item) => (
                    <li key={item.rule_id}>
                      {item.name}: {item.reasons.join("; ")}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        </>
      )}
    </div>
  );
}

function DestinationChecks({
  destinations,
  disabled = false,
  selected,
  onToggle,
  title,
}: {
  destinations: NotificationDestination[];
  disabled?: boolean;
  selected: string[];
  onToggle: (destinationId: string) => void;
  title: string;
}) {
  return (
    <fieldset>
      <legend className="text-xs font-medium">{title}</legend>
      <div className="mt-1 flex flex-wrap gap-3">
        {destinations.length === 0 ? (
          <span className="text-xs text-[var(--muted-foreground)]">Add a destination first.</span>
        ) : destinations.map((destination) => (
          <label className="flex items-center gap-1.5 text-xs" key={destination.id}>
            <input
              checked={selected.includes(destination.id)}
              disabled={disabled}
              onChange={() => onToggle(destination.id)}
              type="checkbox"
            />
            {destination.name} ({destination.provider})
          </label>
        ))}
      </div>
    </fieldset>
  );
}
