import { useCallback, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { Inbox, RefreshCw } from "lucide-react";
import { ingestionApi } from "../api/client";
import { StatusBadge } from "../components/ui/Badge";
import { Button } from "../components/ui/Button";
import { EmptyState } from "../components/ui/EmptyState";
import { PageHeader } from "../components/ui/PageHeader";
import { TableSkeleton } from "../components/ui/TableSkeleton";
import type { IngestionEvent } from "../types";
import { formatBytes } from "../utils/format";

const POLL_MS = 3000;

function formatSize(size: number | null): string {
  if (size == null) return "—";
  if (size === 0) return "0 B";
  return formatBytes(size);
}

function formatWhen(value: string | null): string {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

function errorText(err: unknown): string {
  return err instanceof Error ? err.message : "Request failed";
}

export function IngestionPage() {
  const [events, setEvents] = useState<IngestionEvent[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [scanning, setScanning] = useState(false);
  const [scanToken, setScanToken] = useState<string | null>(null);
  const [retrying, setRetrying] = useState(false);
  const [reprocessingId, setReprocessingId] = useState<number | null>(null);
  const requestId = useRef(0);
  const hasEvents = useRef(false);

  const load = useCallback(async (initial: boolean) => {
    const id = ++requestId.current;
    try {
      const rows = await ingestionApi.listEvents();
      if (id !== requestId.current) return;
      hasEvents.current = true;
      setEvents(rows);
      setError(null);
    } catch (err) {
      if (id !== requestId.current) return;
      const message = errorText(err);
      if (initial || !hasEvents.current) setError(message);
      else setNotice(message);
    } finally {
      if (id === requestId.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load(true);
    const timer = window.setInterval(() => {
      void load(false);
    }, POLL_MS);
    return () => window.clearInterval(timer);
  }, [load]);

  async function scan() {
    setScanning(true);
    setNotice(null);
    let token = scanToken;
    let registered = 0;
    let already = 0;
    let pages = 0;
    try {
      do {
        const result = await ingestionApi.scan(token);
        registered += result.registered;
        already += result.already_recorded;
        token = result.truncated ? result.continuation_token : null;
        pages += 1;
      } while (token && pages < 20);
      setScanToken(token);
      const more = token ? " Scan again to continue with the rest of the prefix." : "";
      setNotice(
        `Registered ${registered} file${registered === 1 ? "" : "s"}. ` +
          `${already} already recorded.${more}`,
      );
      await load(false);
    } catch (err) {
      setNotice(errorText(err));
    } finally {
      setScanning(false);
    }
  }

  async function retryFailed() {
    setRetrying(true);
    setNotice(null);
    try {
      const result = await ingestionApi.retryFailed();
      const more =
        result.remaining > 0 ? ` ${result.remaining} failed arrival${result.remaining === 1 ? "" : "s"} still need a retry.` : "";
      setNotice(
        result.recovered === 0
          ? `No failed arrivals were recovered.${more}`
          : `Recovered ${result.recovered} failed arrival${result.recovered === 1 ? "" : "s"}.${more}`,
      );
      await load(false);
    } catch (err) {
      setNotice(errorText(err));
    } finally {
      setRetrying(false);
    }
  }

  async function reprocess(eventId: number) {
    setReprocessingId(eventId);
    setNotice(null);
    try {
      await ingestionApi.reprocess(eventId);
      await load(false);
    } catch (err) {
      setNotice(errorText(err));
    } finally {
      setReprocessingId(null);
    }
  }

  return (
    <div className="page ingestion-page">
      <PageHeader
        title="Ingestion"
        description="Files that land in the inbound folder show up here on their own. A folder under that prefix is one package. A file sitting loose in the prefix stays unresolved."
        actions={
          <>
            <Button variant="ghost" onClick={() => void retryFailed()} disabled={retrying || scanning}>
              {retrying ? "Retrying…" : "Retry failed"}
            </Button>
            <Button variant="primary" onClick={() => void scan()} disabled={scanning || retrying}>
              {scanning ? "Scanning…" : scanToken ? "Continue scan" : "Scan existing files"}
            </Button>
          </>
        }
      />

      <p className="ingestion-live">
        <RefreshCw size={14} aria-hidden />
        Watching for new files
      </p>

      {notice && <p className="ingestion-notice">{notice}</p>}
      {error && <div className="error-banner" role="alert">{error}</div>}

      {loading ? (
        <TableSkeleton rows={6} cols={7} />
      ) : error && events.length === 0 ? null : events.length === 0 ? (
        <EmptyState
          icon={Inbox}
          title="No files registered yet"
          description="Drop a folder on Upload, or put objects under the inbound prefix in S3. This page updates on its own."
        />
      ) : (
        <div className="data-table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                <th>File</th>
                <th>Package</th>
                <th className="num">Size</th>
                <th>Received</th>
                <th>Version</th>
                <th>Status</th>
                <th></th>
              </tr>
            </thead>
            <tbody>
              {events.map((event) => (
                <tr key={event.id}>
                  <td>
                    <div className="ingestion-file">{event.filename}</div>
                    <div className="ingestion-uri" title={event.storage_uri}>
                      {event.storage_uri}
                    </div>
                  </td>
                  <td>
                    {event.package_name && event.package_prefix ? (
                      <Link to={`/storage?prefix=${encodeURIComponent(event.package_prefix)}`}>
                        {event.package_name}
                      </Link>
                    ) : (
                      <span className="ingestion-unresolved">Unresolved</span>
                    )}
                  </td>
                  <td className="num">{formatSize(event.size_bytes)}</td>
                  <td>{formatWhen(event.event_time)}</td>
                  <td>{event.version_id ?? "—"}</td>
                  <td>
                    <StatusBadge value={event.status} />
                    {event.error_message && (
                      <div className="ingestion-error" title={event.error_message}>
                        {event.error_message}
                      </div>
                    )}
                  </td>
                  <td className="actions-cell">
                    <Button
                      variant="subtle"
                      onClick={() => void reprocess(event.id)}
                      disabled={reprocessingId === event.id}
                    >
                      {reprocessingId === event.id ? "Reprocessing…" : "Reprocess"}
                    </Button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
