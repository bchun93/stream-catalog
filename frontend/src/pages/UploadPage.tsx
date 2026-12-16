import { useCallback, useEffect, useRef, useState, type DragEvent, type InputHTMLAttributes } from "react";
import { CheckCircle2, FileUp, FolderUp, Loader2, Upload, XCircle } from "lucide-react";
import { Link } from "react-router-dom";
import { storageApi } from "../api/client";
import { PageHeader } from "../components/ui/PageHeader";
import type { StorageConfig } from "../types";
import {
  packageFromBrowserFiles,
  packagesFromDataTransfer,
  type DroppedPackage,
} from "../utils/packageDrop";

type UploadStatus = "pending" | "uploading" | "done" | "error";

interface UploadItem {
  id: string;
  file: File;
  status: UploadStatus;
  storageUri?: string;
  error?: string;
}

interface PackageFileState {
  relativePath: string;
  size: number;
  status: UploadStatus;
  error?: string;
}

interface PackageUploadState {
  id: string;
  name: string;
  status: UploadStatus;
  prefix?: string;
  storageUri?: string;
  error?: string;
  files: PackageFileState[];
}

const PACKAGE_UPLOAD_CONCURRENCY = 3;
const PACKAGE_MAX_FILES = 1000;

function formatBytes(n: number) {
  if (n >= 1e9) return `${(n / 1e9).toFixed(1)} GB`;
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)} MB`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)} KB`;
  return `${n} B`;
}

/** Keep display name readable; make the S3 object key unique to avoid overwrites. */
function uniqueUploadFilename(name: string): string {
  const base = name.includes(".") ? name.slice(0, name.lastIndexOf(".")) : name;
  const ext = name.includes(".") ? name.slice(name.lastIndexOf(".")) : "";
  const stamp = Date.now().toString(36);
  const rand = crypto.randomUUID().slice(0, 8);
  return `${base}-${stamp}-${rand}${ext}`;
}

function sleep(ms: number) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function putWithRetry(url: string, init: RequestInit, signal: AbortSignal): Promise<Response> {
  let last: unknown;
  for (let attempt = 0; attempt < 3; attempt += 1) {
    if (signal.aborted) throw new DOMException("Upload cancelled", "AbortError");
    try {
      const response = await fetch(url, { ...init, signal });
      if (response.ok) return response;
      const error = new Error(`Upload failed (${response.status})`);
      if (response.status >= 400 && response.status < 500 && response.status !== 429) throw error;
      last = error;
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") throw error;
      if (error instanceof Error && /^Upload failed \(4/.test(error.message)) throw error;
      last = error;
    }
    if (attempt < 2) await sleep(400 * (attempt + 1));
  }
  throw last instanceof Error ? last : new Error("Upload failed");
}

function uploadErrorMessage(error: unknown): string {
  if (error instanceof DOMException && error.name === "AbortError") return "Upload cancelled";
  return error instanceof Error ? error.message : "Upload failed";
}

function objectAlreadyExists(error: unknown): boolean {
  return error instanceof Error && error.message.toLowerCase().includes("already exists");
}

function isRetryableComplete(error: unknown): boolean {
  const message = error instanceof Error ? error.message.toLowerCase() : "";
  return /502|503|504|waking|unavailable|complete failed/.test(message);
}

async function completeWithRetry(body: {
  key: string;
  upload_id: string;
  parts: { part_number: number; etag: string }[];
}) {
  let last: unknown;
  for (let attempt = 0; attempt < 3; attempt += 1) {
    try {
      return await storageApi.completePackageUpload(body);
    } catch (error) {
      last = error;
      if (!isRetryableComplete(error) || attempt === 2) throw error;
      await sleep(400 * (attempt + 1));
    }
  }
  throw last instanceof Error ? last : new Error("Upload failed");
}

async function mapPool<T>(
  items: T[],
  limit: number,
  worker: (item: T, index: number) => Promise<void>
) {
  let cursor = 0;
  const run = async () => {
    while (cursor < items.length) {
      const index = cursor;
      cursor += 1;
      await worker(items[index], index);
    }
  };
  await Promise.all(Array.from({ length: Math.min(limit, items.length) }, () => run()));
}

export function UploadPage() {
  const fileInputRef = useRef<HTMLInputElement>(null);
  const folderInputRef = useRef<HTMLInputElement>(null);
  const dragDepthRef = useRef(0);
  const uploadingRef = useRef(false);
  const cancelRef = useRef<AbortController | null>(null);
  const [config, setConfig] = useState<StorageConfig | null>(null);
  const [configError, setConfigError] = useState<string | null>(null);
  const [dragActive, setDragActive] = useState(false);
  const [items, setItems] = useState<UploadItem[]>([]);
  const [packages, setPackages] = useState<PackageUploadState[]>([]);
  const [uploading, setUploading] = useState(false);
  const [dropError, setDropError] = useState<string | null>(null);

  const loadConfig = useCallback(() => {
    let cancelled = false;
    storageApi
      .getConfig()
      .then((loaded) => {
        if (!cancelled) {
          setConfig(loaded);
          setConfigError(null);
        }
      })
      .catch((e) => {
        if (!cancelled) {
          setConfigError(e instanceof Error ? e.message : "Failed to load storage config");
        }
      });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => loadConfig(), [loadConfig]);

  const updateItem = useCallback((id: string, patch: Partial<UploadItem>) => {
    setItems((prev) => prev.map((item) => (item.id === id ? { ...item, ...patch } : item)));
  }, []);

  const updatePackage = useCallback((id: string, patch: Partial<PackageUploadState>) => {
    setPackages((prev) => prev.map((item) => (item.id === id ? { ...item, ...patch } : item)));
  }, []);

  const updatePackageFile = useCallback(
    (id: string, relativePath: string, patch: Partial<PackageFileState>) => {
      setPackages((prev) =>
        prev.map((item) => {
          if (item.id !== id) return item;
          const files = item.files.map((file) =>
            file.relativePath === relativePath ? { ...file, ...patch } : file
          );
          const failed = files.some((file) => file.status === "error");
          const finished = files.every((file) => file.status === "done" || file.status === "error");
          return {
            ...item,
            files,
            status: finished ? (failed ? "error" : "done") : item.status,
          };
        })
      );
    },
    []
  );

  const uploadFiles = useCallback(
    async (files: File[]) => {
      if (!files.length || uploadingRef.current) return;
      uploadingRef.current = true;
      const controller = new AbortController();
      cancelRef.current = controller;

      const newItems: UploadItem[] = files.map((file) => ({
        id: `${file.name}-${file.size}-${file.lastModified}-${crypto.randomUUID()}`,
        file,
        status: "pending",
      }));

      setItems((prev) => [...newItems, ...prev]);
      setUploading(true);

      try {
        for (const item of newItems) {
          if (controller.signal.aborted) {
            updateItem(item.id, { status: "error", error: "Upload cancelled" });
            continue;
          }
          updateItem(item.id, { status: "uploading", error: undefined });
          try {
            // Unique object key so re-drops of the same name do not silently overwrite.
            const uniqueName = uniqueUploadFilename(item.file.name);
            const presigned = await storageApi.presignUpload({
              prefix: "",
              filename: uniqueName,
              content_type: item.file.type || undefined,
            });
            const response = await fetch(presigned.upload_url, {
              method: presigned.method,
              headers: presigned.headers,
              body: item.file,
              signal: controller.signal,
            });
            if (!response.ok) {
              throw new Error(`Upload failed (${response.status})`);
            }
            updateItem(item.id, {
              status: "done",
              storageUri: presigned.storage_uri,
            });
          } catch (e) {
            updateItem(item.id, {
              status: "error",
              error: uploadErrorMessage(e),
            });
          }
        }
      } finally {
        cancelRef.current = null;
        uploadingRef.current = false;
        setUploading(false);
        if (fileInputRef.current) fileInputRef.current.value = "";
      }
    },
    [updateItem],
  );

  const uploadPackages = useCallback(
    async (dropped: DroppedPackage[]) => {
      if (!dropped.length || uploadingRef.current) return;
      const oversized = dropped.find((pkg) => pkg.files.length > PACKAGE_MAX_FILES);
      if (oversized) {
        setDropError(
          `A package can contain at most ${PACKAGE_MAX_FILES} files. ${oversized.packageName} has ${oversized.files.length}.`
        );
        return;
      }
      uploadingRef.current = true;
      setUploading(true);
      const controller = new AbortController();
      cancelRef.current = controller;
      const queued = dropped.map((pkg) => ({
        id: `${pkg.packageName}-${crypto.randomUUID()}`,
        name: pkg.packageName,
        status: "pending" as const,
        files: pkg.files.map((item) => ({
          relativePath: item.relativePath,
          size: item.file.size,
          status: "pending" as const,
        })),
        source: pkg,
      }));
      setPackages((prev) => [...queued.map(({ source: _source, ...item }) => item), ...prev]);
      try {
        for (const pkg of queued) {
          updatePackage(pkg.id, { status: "uploading" });
          let presigned;
          try {
            presigned = await storageApi.presignPackage({
              package_name: pkg.name,
              files: pkg.source.files.map((item) => ({
                relative_path: item.relativePath,
                content_type: item.file.type || undefined,
                size_bytes: item.file.size,
              })),
            });
          } catch (error) {
            const message = uploadErrorMessage(error);
            updatePackage(pkg.id, { status: "error", error: message });
            for (const file of pkg.source.files) {
              updatePackageFile(pkg.id, file.relativePath, { status: "error", error: message });
            }
            continue;
          }
          updatePackage(pkg.id, {
            prefix: presigned.prefix,
            storageUri: presigned.storage_uri,
          });
          const finishedUploadIds = new Set<string>();
          try {
            await mapPool(presigned.files, PACKAGE_UPLOAD_CONCURRENCY, async (target) => {
              const source = pkg.source.files.find(
                (item) => item.relativePath === target.source_path
              );
              if (!source) {
                updatePackageFile(pkg.id, target.source_path, {
                  status: "error",
                  error: `Missing local file for ${target.source_path}`,
                });
                return;
              }
              if (controller.signal.aborted) {
                updatePackageFile(pkg.id, source.relativePath, {
                  status: "error",
                  error: "Upload cancelled",
                });
                return;
              }
              updatePackageFile(pkg.id, source.relativePath, { status: "uploading" });
              try {
                if (target.parts?.length && target.upload_id) {
                  const completed: { part_number: number; etag: string }[] = [];
                  try {
                    for (const part of target.parts) {
                      const response = await putWithRetry(
                        part.upload_url,
                        { method: "PUT", body: source.file.slice(part.byte_start, part.byte_end) },
                        controller.signal
                      );
                      const etag = response.headers.get("ETag");
                      if (!etag) {
                        throw new Error(
                          "S3 did not return an ETag. The bucket CORS config must expose ETag."
                        );
                      }
                      completed.push({ part_number: part.part_number, etag });
                    }
                    await completeWithRetry({
                      key: target.key,
                      upload_id: target.upload_id,
                      parts: completed,
                    });
                    finishedUploadIds.add(target.upload_id);
                  } catch (error) {
                    if (objectAlreadyExists(error)) {
                      finishedUploadIds.add(target.upload_id);
                      updatePackageFile(pkg.id, source.relativePath, { status: "done" });
                      return;
                    }
                    await storageApi
                      .abortPackageUpload({ key: target.key, upload_id: target.upload_id })
                      .catch(() => undefined);
                    throw error;
                  }
                } else {
                  if (!target.upload_url) throw new Error("Missing upload URL");
                  await putWithRetry(
                    target.upload_url,
                    { method: target.method, headers: target.headers, body: source.file },
                    controller.signal
                  );
                }
                updatePackageFile(pkg.id, source.relativePath, { status: "done" });
              } catch (error) {
                updatePackageFile(pkg.id, source.relativePath, {
                  status: "error",
                  error: uploadErrorMessage(error),
                });
              }
            });
          } catch (error) {
            updatePackage(pkg.id, {
              status: "error",
              error: uploadErrorMessage(error),
            });
          } finally {
            if (controller.signal.aborted) {
              await Promise.all(
                presigned.files
                  .filter((file) => file.upload_id && !finishedUploadIds.has(file.upload_id))
                  .map((file) =>
                    storageApi
                      .abortPackageUpload({ key: file.key, upload_id: file.upload_id ?? "" })
                      .catch(() => undefined)
                  )
              );
            }
          }
        }
      } finally {
        cancelRef.current = null;
        uploadingRef.current = false;
        setUploading(false);
        if (folderInputRef.current) folderInputRef.current.value = "";
      }
    },
    [updatePackage, updatePackageFile]
  );

  const handleFiles = (fileList: ArrayLike<File> | null) => {
    if (!fileList?.length) return;
    void uploadFiles(Array.from(fileList));
  };

  const onDragEnter = (event: DragEvent) => {
    event.preventDefault();
    event.stopPropagation();
    dragDepthRef.current += 1;
    setDragActive(true);
  };

  const onDragLeave = (event: DragEvent) => {
    event.preventDefault();
    event.stopPropagation();
    dragDepthRef.current -= 1;
    if (dragDepthRef.current <= 0) {
      dragDepthRef.current = 0;
      setDragActive(false);
    }
  };

  const onDragOver = (event: DragEvent) => {
    event.preventDefault();
    event.stopPropagation();
  };

  const onDrop = (event: DragEvent) => {
    event.preventDefault();
    event.stopPropagation();
    dragDepthRef.current = 0;
    setDragActive(false);
    const transfer = event.dataTransfer;
    const looseFiles = Array.from(transfer.files);
    void packagesFromDataTransfer(transfer)
      .then((dropped) => {
        if (dropped.length) {
          const usable = dropped.filter((pkg) => pkg.files.length > 0);
          if (!usable.length) {
            setDropError("That folder has no files to upload.");
            return;
          }
          setDropError(null);
          void uploadPackages(usable);
          return;
        }
        const fromPicker = packageFromBrowserFiles(looseFiles);
        if (fromPicker) {
          setDropError(null);
          void uploadPackages([fromPicker]);
          return;
        }
        setDropError(null);
        handleFiles(looseFiles);
      })
      .catch((error: unknown) => {
        setDropError(
          error instanceof Error ? error.message : "Could not read that folder."
        );
      });
  };

  const bucketLabel = config
    ? config.root_prefix
      ? `s3://${config.bucket}/${config.root_prefix}/`
      : `s3://${config.bucket}/`
    : null;
  return (
    <>
      <PageHeader
        title="Upload"
        description="Drop a package folder into the ingest bucket. Relay keeps the folder and uploads every file under one S3 prefix."
      />

      {configError && <div className="error-banner">{configError}</div>}
      {dropError && <div className="error-banner">{dropError}</div>}

      {bucketLabel && (
        <p className="upload-bucket-label mono">{bucketLabel}</p>
      )}

      <button
        type="button"
        className={`upload-dropzone${dragActive ? " is-active" : ""}${uploading ? " is-busy" : ""}`}
        onClick={() => folderInputRef.current?.click()}
        onDragEnter={onDragEnter}
        onDragLeave={onDragLeave}
        onDragOver={onDragOver}
        onDrop={onDrop}
        disabled={uploading}
        aria-label="Drop a package folder here or click to choose one"
      >
        <span className="upload-dropzone-icon" aria-hidden>
          <FolderUp size={32} strokeWidth={1.5} />
        </span>
        <span className="upload-dropzone-title">
          {uploading ? "Uploading…" : "Drop a package folder"}
        </span>
        <span className="upload-dropzone-hint">
          or click to choose a folder. Subfolders stay intact in S3.
        </span>
      </button>

      <div className="upload-secondary-actions">
        <button
          type="button"
          className="btn btn-ghost"
          disabled={uploading}
          onClick={() => fileInputRef.current?.click()}
        >
          <Upload size={16} aria-hidden />
          Upload individual files
        </button>
        {uploading && (
          <button type="button" className="btn btn-ghost" onClick={() => cancelRef.current?.abort()}>
            Cancel upload
          </button>
        )}
      </div>

      <input
        ref={folderInputRef}
        type="file"
        multiple
        hidden
        {...({ webkitdirectory: "", directory: "" } as InputHTMLAttributes<HTMLInputElement>)}
        onChange={(event) => {
          const selected = packageFromBrowserFiles(Array.from(event.target.files ?? []));
          if (selected) {
            setDropError(null);
            void uploadPackages([selected]);
          } else if (event.target.files?.length) {
            setDropError("That folder has no files to upload.");
          }
          event.target.value = "";
        }}
      />
      <input
        ref={fileInputRef}
        type="file"
        multiple
        hidden
        onChange={(event) => handleFiles(event.target.files)}
      />

      {packages.length > 0 && (
        <section className="upload-queue" aria-label="Package uploads">
          <h2 className="upload-queue-title">Packages</h2>
          <ul className="upload-queue-list">
            {packages.map((pkg) => {
              const done = pkg.files.filter((file) => file.status === "done").length;
              const failed = pkg.files.some((file) => file.status === "error");
              return (
                <li key={pkg.id} className={`upload-queue-item status-${pkg.status}`}>
                  <span className="upload-queue-icon" aria-hidden>
                    {pkg.status === "uploading" && (
                      <Loader2 size={18} strokeWidth={1.75} className="upload-spin" />
                    )}
                    {pkg.status === "done" && <CheckCircle2 size={18} strokeWidth={1.75} />}
                    {pkg.status === "error" && <XCircle size={18} strokeWidth={1.75} />}
                    {pkg.status === "pending" && <FolderUp size={18} strokeWidth={1.75} />}
                  </span>
                  <div className="upload-queue-body">
                    <div className="upload-queue-name">{pkg.name}</div>
                    <div className="upload-queue-meta">
                      <span>
                        {done} of {pkg.files.length} files
                        {failed ? " · some failed" : ""}
                      </span>
                      <span>
                        {formatBytes(pkg.files.reduce((sum, file) => sum + file.size, 0))}
                      </span>
                    </div>
                    {pkg.storageUri && (
                      <div className="upload-queue-meta">
                        <span className="mono upload-queue-uri">{pkg.storageUri}</span>
                      </div>
                    )}
                    {pkg.error && <div className="upload-queue-error">{pkg.error}</div>}
                    <ul className="upload-package-files">
                      {pkg.files.map((file) => (
                        <li key={file.relativePath}>
                          <span className="mono">{file.relativePath}</span>
                          <span>
                            {file.status === "error" ? file.error : file.status}
                          </span>
                        </li>
                      ))}
                    </ul>
                    {pkg.prefix && done > 0 && (
                      <div className="upload-queue-actions">
                        <Link className="btn btn-subtle" to={`/storage?prefix=${encodeURIComponent(pkg.prefix)}`}>
                          Open in S3 browser
                        </Link>
                      </div>
                    )}
                  </div>
                </li>
              );
            })}
          </ul>
        </section>
      )}

      {items.length > 0 && (
        <section className="upload-queue" aria-label="Upload queue">
          <h2 className="upload-queue-title">Uploads</h2>
          <ul className="upload-queue-list">
            {items.map((item) => (
              <li key={item.id} className={`upload-queue-item status-${item.status}`}>
                <span className="upload-queue-icon" aria-hidden>
                  {item.status === "pending" && <FileUp size={18} strokeWidth={1.75} />}
                  {item.status === "uploading" && (
                    <Loader2 size={18} strokeWidth={1.75} className="upload-spin" />
                  )}
                  {item.status === "done" && <CheckCircle2 size={18} strokeWidth={1.75} />}
                  {item.status === "error" && <XCircle size={18} strokeWidth={1.75} />}
                </span>
                <div className="upload-queue-body">
                  <div className="upload-queue-name">{item.file.name}</div>
                  <div className="upload-queue-meta">
                    <span>{formatBytes(item.file.size)}</span>
                    {item.status === "pending" && <span>Waiting…</span>}
                    {item.status === "uploading" && <span>Uploading…</span>}
                    {item.status === "done" && item.storageUri && (
                      <span className="mono upload-queue-uri">{item.storageUri}</span>
                    )}
                    {item.status === "error" && (
                      <span className="upload-queue-error">{item.error}</span>
                    )}
                  </div>
                  {item.status === "done" && item.storageUri && (
                    <div className="upload-queue-actions">
                      <Link
                        className="btn btn-subtle"
                        to={`/assets?register=1&uri=${encodeURIComponent(item.storageUri)}&filename=${encodeURIComponent(item.file.name)}&size=${item.file.size}`}
                      >
                        Link to title
                      </Link>
                    </div>
                  )}
                </div>
              </li>
            ))}
          </ul>
        </section>
      )}
    </>
  );
}
