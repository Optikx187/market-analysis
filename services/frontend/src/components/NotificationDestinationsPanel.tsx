import { useEffect, useMemo, useState } from "react";
import {
  apiErrorMessage,
  createNotificationDestination,
  deleteNotificationDestination,
  fetchNotificationDestinations,
  updateNotificationDestination,
  verifyNotificationDestination,
  type NotificationDestination,
  type NotificationProvider,
} from "@/lib/api";

interface ProviderField {
  key: string;
  label: string;
  type?: "password" | "number" | "text";
  required?: boolean;
}

const PROVIDERS: Array<{
  value: NotificationProvider;
  label: string;
  fields: ProviderField[];
}> = [
  {
    value: "discord",
    label: "Discord",
    fields: [
      { key: "WEBHOOK_URL", label: "Webhook URL", type: "password", required: true },
    ],
  },
  {
    value: "telegram",
    label: "Telegram",
    fields: [
      { key: "TELEGRAM_BOT_TOKEN", label: "Bot token", type: "password", required: true },
      { key: "TELEGRAM_CHAT_ID", label: "Chat ID", required: true },
    ],
  },
  {
    value: "slack",
    label: "Slack",
    fields: [
      { key: "WEBHOOK_URL", label: "Webhook URL", type: "password", required: true },
    ],
  },
  {
    value: "email",
    label: "Email",
    fields: [
      { key: "SMTP_HOST", label: "SMTP host", required: true },
      { key: "SMTP_PORT", label: "SMTP port", type: "number" },
      { key: "SMTP_USER", label: "SMTP username" },
      { key: "SMTP_PASSWORD", label: "SMTP password", type: "password" },
      { key: "EMAIL_FROM", label: "From address" },
      { key: "EMAIL_TO", label: "To address", required: true },
    ],
  },
  {
    value: "sms",
    label: "SMS",
    fields: [
      { key: "TWILIO_ACCOUNT_SID", label: "Account SID", type: "password", required: true },
      { key: "TWILIO_AUTH_TOKEN", label: "Auth token", type: "password", required: true },
      { key: "TWILIO_FROM_NUMBER", label: "From number", required: true },
      { key: "SMS_TO_NUMBER", label: "To number", required: true },
    ],
  },
];

const statusClass = {
  healthy: "bg-green-500",
  degraded: "bg-red-500",
  unverified: "bg-yellow-500",
};

interface NotificationDestinationsPanelProps {
  canManage: boolean;
}

export default function NotificationDestinationsPanel({
  canManage,
}: NotificationDestinationsPanelProps) {
  const [destinations, setDestinations] = useState<NotificationDestination[]>([]);
  const [loading, setLoading] = useState(true);
  const [showForm, setShowForm] = useState(false);
  const [name, setName] = useState("");
  const [provider, setProvider] = useState<NotificationProvider>("discord");
  const [configuration, setConfiguration] = useState<Record<string, string>>({});
  const [pendingId, setPendingId] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState<{
    type: "success" | "error";
    text: string;
  } | null>(null);
  const providerDefinition = useMemo(
    () => PROVIDERS.find((candidate) => candidate.value === provider) ?? PROVIDERS[0],
    [provider],
  );

  const load = async () => {
    setLoading(true);
    try {
      setDestinations(await fetchNotificationDestinations());
    } catch (error) {
      setMessage({
        type: "error",
        text: apiErrorMessage(error, "Unable to load notification destinations."),
      });
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void load();
  }, []);

  const resetForm = () => {
    setName("");
    setConfiguration({});
    setShowForm(false);
  };

  const create = async () => {
    setSaving(true);
    setMessage(null);
    try {
      await createNotificationDestination({
        name,
        provider,
        configuration: Object.fromEntries(
          Object.entries(configuration).filter(([, value]) => value !== ""),
        ),
      });
      resetForm();
      await load();
      window.dispatchEvent(new Event("notification-destinations-changed"));
      setMessage({
        type: "success",
        text: "Destination saved. Its secret values will not be shown again.",
      });
    } catch (error) {
      setMessage({
        type: "error",
        text: apiErrorMessage(error, "Unable to save the destination."),
      });
    } finally {
      setSaving(false);
    }
  };

  const runAction = async (
    destinationId: string,
    action: () => Promise<unknown>,
    success: string,
  ) => {
    setPendingId(destinationId);
    setMessage(null);
    try {
      await action();
      await load();
      window.dispatchEvent(new Event("notification-destinations-changed"));
      setMessage({ type: "success", text: success });
    } catch (error) {
      setMessage({
        type: "error",
        text: apiErrorMessage(error, "Destination update failed."),
      });
    } finally {
      setPendingId(null);
    }
  };

  return (
    <div className="mt-6 border-t border-[var(--border)] pt-4">
      <div className="flex items-start justify-between gap-3">
        <div>
          <h3 className="text-sm font-medium">Workspace notification destinations</h3>
          <p className="mt-1 text-xs text-[var(--muted-foreground)]">
            Add multiple provider destinations. Secrets are encrypted and masked after save.
          </p>
        </div>
        {canManage && (
          <button
            className="rounded bg-[var(--primary)] px-3 py-1.5 text-xs font-medium text-[var(--primary-foreground)]"
            onClick={() => setShowForm((visible) => !visible)}
            type="button"
          >
            {showForm ? "Cancel" : "Add destination"}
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

      {showForm && (
        <div className="mt-3 space-y-3 rounded border p-3">
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="text-xs font-medium">
              Name
              <input
                aria-label="Destination name"
                className="mt-1 w-full rounded border bg-[var(--input)] px-3 py-1.5 text-sm"
                onChange={(event) => setName(event.target.value)}
                placeholder="Trading alerts"
                value={name}
              />
            </label>
            <label className="text-xs font-medium">
              Provider
              <select
                aria-label="Destination provider"
                className="mt-1 w-full rounded border bg-[var(--input)] px-3 py-1.5 text-sm"
                onChange={(event) => {
                  setProvider(event.target.value as NotificationProvider);
                  setConfiguration({});
                }}
                value={provider}
              >
                {PROVIDERS.map((candidate) => (
                  <option key={candidate.value} value={candidate.value}>
                    {candidate.label}
                  </option>
                ))}
              </select>
            </label>
          </div>
          <div className="grid gap-3 sm:grid-cols-2">
            {providerDefinition.fields.map((field) => (
              <label className="text-xs font-medium" key={field.key}>
                {field.label}{field.required ? " *" : ""}
                <input
                  aria-label={field.label}
                  autoComplete="off"
                  className="mt-1 w-full rounded border bg-[var(--input)] px-3 py-1.5 text-sm"
                  onChange={(event) => setConfiguration({
                    ...configuration,
                    [field.key]: event.target.value,
                  })}
                  type={field.type ?? "text"}
                  value={configuration[field.key] ?? ""}
                />
              </label>
            ))}
          </div>
          <div className="flex justify-end">
            <button
              className="rounded bg-[var(--primary)] px-4 py-1.5 text-xs font-medium text-[var(--primary-foreground)] disabled:opacity-50"
              disabled={saving || !name.trim()}
              onClick={() => void create()}
              type="button"
            >
              {saving ? "Saving..." : "Save destination"}
            </button>
          </div>
        </div>
      )}

      {loading ? (
        <div className="mt-3 text-sm text-[var(--muted-foreground)]">Loading destinations...</div>
      ) : destinations.length === 0 ? (
        <div className="mt-3 rounded border border-dashed p-3 text-sm text-[var(--muted-foreground)]">
          No destinations are configured for this workspace.
        </div>
      ) : (
        <div className="mt-3 space-y-2">
          {destinations.map((destination) => {
            const isPending = pendingId === destination.id;
            return (
              <div className="rounded border p-3" key={destination.id}>
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div>
                    <div className="flex items-center gap-2">
                      <span
                        aria-label={`Health: ${destination.health_status}`}
                        className={`h-2.5 w-2.5 rounded-full ${statusClass[destination.health_status]}`}
                      />
                      <span className="text-sm font-medium">{destination.name}</span>
                      <span className="rounded bg-[var(--secondary)] px-2 py-0.5 text-xs capitalize">
                        {destination.provider}
                      </span>
                    </div>
                    <div className="mt-1 text-xs text-[var(--muted-foreground)]">
                      {destination.enabled ? "Enabled" : "Disabled"} · {destination.health_status}
                      {destination.last_verified_at
                        ? ` · verified ${new Date(destination.last_verified_at).toLocaleString()}`
                        : ""}
                    </div>
                    <div className="mt-2 flex flex-wrap gap-2">
                      {Object.entries(destination.masked_configuration).map(([key, value]) => (
                        <span className="rounded bg-[var(--background)] px-2 py-1 text-xs" key={key}>
                          {key}: {value}
                        </span>
                      ))}
                    </div>
                  </div>
                  {canManage && (
                    <div className="flex flex-wrap gap-2">
                      <button
                        className="rounded bg-[var(--secondary)] px-3 py-1 text-xs disabled:opacity-50"
                        disabled={isPending || !destination.enabled}
                        onClick={() => void runAction(
                          destination.id,
                          () => verifyNotificationDestination(destination.id),
                          "Safe test event delivered and destination health updated.",
                        )}
                        type="button"
                      >
                        Verify
                      </button>
                      <button
                        className="rounded bg-[var(--secondary)] px-3 py-1 text-xs disabled:opacity-50"
                        disabled={isPending}
                        onClick={() => void runAction(
                          destination.id,
                          () => updateNotificationDestination(destination.id, {
                            enabled: !destination.enabled,
                          }),
                          `Destination ${destination.enabled ? "disabled" : "enabled"}.`,
                        )}
                        type="button"
                      >
                        {destination.enabled ? "Disable" : "Enable"}
                      </button>
                      <button
                        className="rounded border border-red-600/50 px-3 py-1 text-xs text-red-400 disabled:opacity-50"
                        disabled={isPending}
                        onClick={() => {
                          if (window.confirm(`Delete destination "${destination.name}"?`)) {
                            void runAction(
                              destination.id,
                              () => deleteNotificationDestination(destination.id),
                              "Destination deleted.",
                            );
                          }
                        }}
                        type="button"
                      >
                        Delete
                      </button>
                    </div>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
