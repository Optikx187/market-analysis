import { useEffect, useState } from "react";
import {
  apiErrorMessage,
  fetchNotificationDeliveries,
  fetchNotificationDelivery,
  fetchNotificationDeliveryPreview,
  replayNotificationDelivery,
  type NotificationDelivery,
  type NotificationDeliveryPreview,
  type NotificationDeliveryStatus,
} from "@/lib/api";

const statuses: Array<{
  value: NotificationDeliveryStatus;
  label: string;
}> = [
  { value: "queued", label: "Queued" },
  { value: "retry_scheduled", label: "Retrying" },
  { value: "running", label: "Running" },
  { value: "succeeded", label: "Succeeded" },
  { value: "dead_letter", label: "Dead letter" },
];

const statusClass: Record<NotificationDeliveryStatus, string> = {
  queued: "bg-blue-500/15 text-blue-300",
  retry_scheduled: "bg-amber-500/15 text-amber-300",
  running: "bg-indigo-500/15 text-indigo-300",
  succeeded: "bg-green-500/15 text-green-300",
  dead_letter: "bg-red-500/15 text-red-300",
};

interface NotificationDeliveryPanelProps {
  canManage: boolean;
}

export default function NotificationDeliveryPanel({
  canManage,
}: NotificationDeliveryPanelProps) {
  const [status, setStatus] = useState<NotificationDeliveryStatus | "">("");
  const [deliveries, setDeliveries] = useState<NotificationDelivery[]>([]);
  const [counts, setCounts] = useState<
    Partial<Record<NotificationDeliveryStatus, number>>
  >({});
  const [selected, setSelected] = useState<NotificationDelivery | null>(null);
  const [preview, setPreview] = useState<NotificationDeliveryPreview | null>(
    null,
  );
  const [hasMore, setHasMore] = useState(false);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [pendingId, setPendingId] = useState<string | null>(null);
  const [message, setMessage] = useState<{
    type: "success" | "error";
    text: string;
  } | null>(null);

  const load = async (selectedStatus = status, append = false) => {
    setLoading(true);
    try {
      const result = await fetchNotificationDeliveries(
        selectedStatus || undefined,
        append ? nextCursor ?? undefined : undefined,
      );
      setDeliveries((current) =>
        append ? [...current, ...result.deliveries] : result.deliveries,
      );
      setCounts(result.counts);
      setHasMore(result.has_more);
      setNextCursor(result.next_cursor);
    } catch (error) {
      setMessage({
        type: "error",
        text: apiErrorMessage(error, "Unable to load notification deliveries."),
      });
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void load();
  }, [status]);

  const openDetails = async (deliveryId: string) => {
    setPendingId(deliveryId);
    setMessage(null);
    setSelected(null);
    setPreview(null);
    try {
      const [detail, renderedPreview] = await Promise.all([
        fetchNotificationDelivery(deliveryId),
        fetchNotificationDeliveryPreview(deliveryId),
      ]);
      setSelected(detail);
      setPreview(renderedPreview);
    } catch (error) {
      setMessage({
        type: "error",
        text: apiErrorMessage(error, "Unable to load delivery receipts."),
      });
    } finally {
      setPendingId(null);
    }
  };

  const replay = async (deliveryId: string) => {
    setPendingId(deliveryId);
    setMessage(null);
    try {
      setSelected(await replayNotificationDelivery(deliveryId));
      setMessage({
        type: "success",
        text: "Dead-letter delivery queued for another attempt.",
      });
      await load();
    } catch (error) {
      setMessage({
        type: "error",
        text: apiErrorMessage(error, "Unable to replay delivery."),
      });
    } finally {
      setPendingId(null);
    }
  };

  return (
    <div className="mb-4 rounded border p-3">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 className="text-sm font-medium">Notification delivery operations</h3>
          <p className="mt-1 text-xs text-[var(--muted-foreground)]">
            Inspect durable delivery status, retry receipts, and dead letters for
            this workspace.
          </p>
        </div>
        <div className="flex gap-2">
          <label className="sr-only" htmlFor="notification-delivery-status">
            Delivery status
          </label>
          <select
            className="rounded border bg-[var(--input)] px-2 py-1 text-xs"
            id="notification-delivery-status"
            onChange={(event) => {
              setSelected(null);
              setStatus(
                event.target.value as NotificationDeliveryStatus | "",
              );
            }}
            value={status}
          >
            <option value="">All statuses</option>
            {statuses.map((item) => (
              <option key={item.value} value={item.value}>
                {item.label}
              </option>
            ))}
          </select>
          <button
            className="rounded bg-[var(--secondary)] px-3 py-1 text-xs disabled:opacity-50"
            disabled={loading}
            onClick={() => void load()}
            type="button"
          >
            Refresh
          </button>
        </div>
      </div>

      <div className="mt-3 grid grid-cols-2 gap-2 sm:grid-cols-5">
        {statuses.map((item) => (
          <button
            className={`rounded border p-2 text-left ${
              status === item.value ? "border-[var(--primary)]" : ""
            }`}
            key={item.value}
            onClick={() => {
              setSelected(null);
              setStatus(item.value);
            }}
            type="button"
          >
            <div className="text-lg font-semibold">
              {counts[item.value] ?? 0}
            </div>
            <div className="text-xs text-[var(--muted-foreground)]">
              {item.label}
            </div>
          </button>
        ))}
      </div>

      {message && (
        <div
          className={`mt-3 rounded border p-2 text-xs ${
            message.type === "error"
              ? "border-red-600/50 text-red-300"
              : "border-green-600/50 text-green-300"
          }`}
          role="status"
        >
          {message.text}
        </div>
      )}

      <div className="mt-3 space-y-2">
        {loading ? (
          <p className="text-xs text-[var(--muted-foreground)]">
            Loading deliveries...
          </p>
        ) : deliveries.length === 0 ? (
          <p className="text-xs text-[var(--muted-foreground)]">
            No deliveries match this status.
          </p>
        ) : (
          deliveries.map((delivery) => (
            <div className="rounded border p-3" key={delivery.id}>
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-medium">
                      {delivery.destination_name}
                    </span>
                    <span className="rounded bg-[var(--secondary)] px-2 py-0.5 text-xs capitalize">
                      {delivery.provider}
                    </span>
                    <span
                      className={`rounded px-2 py-0.5 text-xs ${
                        statusClass[delivery.status]
                      }`}
                    >
                      {delivery.status.replace("_", " ")}
                    </span>
                  </div>
                  <div className="mt-1 text-xs text-[var(--muted-foreground)]">
                    {delivery.event_type} · attempts {delivery.attempt_count}/
                    {delivery.max_attempts} ·{" "}
                    {new Date(delivery.created_at).toLocaleString()}
                  </div>
                  {delivery.last_error_message && (
                    <div className="mt-1 text-xs text-red-300">
                      {delivery.last_error_code
                        ? `${delivery.last_error_code}: `
                        : ""}
                      {delivery.last_error_message}
                    </div>
                  )}
                </div>
                <button
                  className="rounded bg-[var(--secondary)] px-3 py-1 text-xs disabled:opacity-50"
                  disabled={pendingId === delivery.id}
                  onClick={() => void openDetails(delivery.id)}
                  type="button"
                >
                  Receipts
                </button>
              </div>
            </div>
          ))
        )}
      </div>
      {hasMore && (
        <button
          className="mt-3 rounded bg-[var(--secondary)] px-3 py-1 text-xs disabled:opacity-50"
          disabled={loading}
          onClick={() => void load(status, true)}
          type="button"
        >
          Load more
        </button>
      )}

      {selected && (
        <div className="mt-3 rounded border border-[var(--primary)]/40 p-3">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div>
              <h4 className="text-sm font-medium">
                Delivery receipts · {selected.destination_name}
              </h4>
              <div className="mt-1 text-xs text-[var(--muted-foreground)]">
                Provider receipt: {selected.provider_message_id ?? "not issued"}
                {selected.replay_count
                  ? ` · replayed ${selected.replay_count} time(s)`
                  : ""}
              </div>
            </div>
            <div className="flex gap-2">
              {selected.status === "dead_letter" && canManage && (
                <button
                  className="rounded bg-[var(--primary)] px-3 py-1 text-xs font-medium text-[var(--primary-foreground)] disabled:opacity-50"
                  disabled={pendingId === selected.id}
                  onClick={() => {
                    if (
                      window.confirm(
                        `Replay delivery to "${selected.destination_name}"?`,
                      )
                    ) {
                      void replay(selected.id);
                    }
                  }}
                  type="button"
                >
                  Replay
                </button>
              )}
              <button
                className="rounded bg-[var(--secondary)] px-3 py-1 text-xs"
                onClick={() => {
                  setSelected(null);
                  setPreview(null);
                }}
                type="button"
              >
                Close
              </button>
            </div>
          </div>
          {selected.attempts.length === 0 ? (
            <p className="mt-3 text-xs text-[var(--muted-foreground)]">
              No worker attempts have been recorded.
            </p>
          ) : (
            <div className="mt-3 space-y-2">
              {selected.attempts.map((attempt) => (
                <div
                  className="rounded bg-[var(--background)] p-2 text-xs"
                  key={attempt.attempt_number}
                >
                  <div className="font-medium">
                    Attempt {attempt.attempt_number} ·{" "}
                    {attempt.outcome.replace("_", " ")}
                  </div>
                  <div className="mt-1 text-[var(--muted-foreground)]">
                    {new Date(attempt.completed_at).toLocaleString()} ·{" "}
                    {attempt.provider_message_id ?? "no provider receipt"}
                  </div>
                  {attempt.error_message && (
                    <div className="mt-1 text-red-300">
                      {attempt.error_code ? `${attempt.error_code}: ` : ""}
                      {attempt.error_message}
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
          {preview && (
            <div className="mt-3 rounded bg-[var(--background)] p-3">
              <div className="text-xs font-medium">
                {preview.provider} preview · {preview.template_version}
                {preview.truncated ? " · shortened for provider limit" : ""}
              </div>
              <div className="mt-1 text-xs text-[var(--muted-foreground)]">
                Subject: {preview.subject} · {preview.character_count} characters
              </div>
              <pre className="mt-2 whitespace-pre-wrap break-words font-sans text-xs">
                {preview.message}
              </pre>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
