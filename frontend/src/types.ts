export type TitleType = "movie" | "series" | "season" | "episode";
export type TitleStatus =
  | "draft"
  | "in_review"
  | "scheduled"
  | "published"
  | "archived";

export type MetadataDisplaySettings = Record<TitleType, string[]>;

export interface MetadataConfig {
  key: string;
  settings: MetadataDisplaySettings;
  defaults: MetadataDisplaySettings;
  updated_at?: string | null;
}

export type AssetType =
  | "video_master"
  | "trailer"
  | "poster"
  | "backdrop"
  | "logo"
  | "still"
  | "cast_photo"
  | "season_poster"
  | "thumbnail"
  | "subtitle"
  | "audio"
  | "caption";

export type ArtworkType =
  | "poster"
  | "backdrop"
  | "logo"
  | "still"
  | "cast_photo"
  | "season_poster";

export interface ArtworkSpecs {
  width?: number | null;
  height?: number | null;
  aspect_ratio?: number | null;
  aspect_ratio_label?: string | null;
  resolution?: string | null;
  language?: string | null;
  country?: string | null;
  vote_average?: number | null;
  vote_count?: number | null;
  label?: string | null;
}

export interface ArtworkItem {
  asset_type: ArtworkType;
  storage_uri: string;
  filename: string;
  mime_type?: string | null;
  language?: string | null;
  resolution?: string | null;
  notes?: string | null;
  specs?: ArtworkSpecs;
}

export type ArtworkRole =
  | "vertical_poster"
  | "box_art"
  | "hero_image"
  | "horizontal_poster"
  | "still_frame"
  | "logo"
  | "season_poster"
  | "cast_photo"
  | "unknown";

export type ArtworkTrainingDecision = "approved" | "corrected" | "rejected";

export interface ArtworkPrediction {
  item: ArtworkItem;
  predicted_role: ArtworkRole;
  confidence: number;
  model_version: string;
  auto_apply: boolean;
  rationale?: string | null;
}

export interface ArtworkClassifyResponse {
  title_id: number;
  threshold: number;
  predictions: ArtworkPrediction[];
}

export interface ArtworkAutoAssignResponse {
  title_id: number;
  threshold: number;
  saved_count: number;
  review_count: number;
  assets: MediaAsset[];
  predictions: ArtworkPrediction[];
}

export interface ArtworkLabelRequest {
  title_id?: number | null;
  item: ArtworkItem;
  assigned_role: ArtworkRole;
  decision: ArtworkTrainingDecision;
  reviewer?: string | null;
  notes?: string | null;
}

export interface ArtworkTrainingExample {
  id: number;
  title_id?: number | null;
  candidate_uri: string;
  filename?: string | null;
  source_asset_type?: ArtworkType | null;
  assigned_role: ArtworkRole;
  decision: ArtworkTrainingDecision;
  reviewer?: string | null;
  notes?: string | null;
  created_at: string;
  updated_at: string;
}

export type AssetStatus =
  | "uploaded"
  | "processing"
  | "ready"
  | "failed"
  | "archived";

export interface Title {
  id: number;
  internal_id?: string | null;
  slug: string;
  name: string;
  title_type: TitleType;
  status: TitleStatus;
  synopsis?: string | null;
  short_description?: string | null;
  release_date?: string | null;
  release_year?: number | null;
  rating?: string | null;
  genres?: string | null;
  territories?: string | null;
  availability_start?: string | null;
  availability_end?: string | null;
  licensor?: string | null;
  studio?: string | null;
  cast?: string | null;
  crew?: string | null;
  eidr?: string | null;
  external_id?: string | null;
  metadata_source?: string | null;
  metadata_json?: string | null;
  parent_id?: number | null;
  season_number?: number | null;
  episode_number?: number | null;
  runtime_minutes?: number | null;
  poster_url?: string | null;
  created_at: string;
  updated_at: string;
}

export interface TitleTree extends Title {
  children: TitleTree[];
}

export interface MediaAsset {
  id: number;
  title_id: number;
  asset_type: AssetType;
  status: AssetStatus;
  filename: string;
  mime_type?: string | null;
  storage_uri: string;
  size_bytes?: number | null;
  checksum?: string | null;
  language?: string | null;
  resolution?: string | null;
  duration_seconds?: number | null;
  codec?: string | null;
  version: number;
  notes?: string | null;
  metadata_json?: string | null;
  specs?: ArtworkSpecs | null;
  created_at: string;
  updated_at: string;
}

export interface MetadataSearchResult {
  external_id: string;
  source: string;
  media_type: string;
  title_type: TitleType;
  name: string;
  release_year?: number | null;
  overview?: string | null;
  poster_url?: string | null;
}

export type IngestJobStatus = "pending" | "running" | "completed" | "failed";
export type IngestItemStatus = "discovered" | "skipped" | "ingested" | "failed";

export type PackageStatus = "draft" | "ready" | "delivered" | "archived";
export type DeliveryMode = "vod" | "linear";
export type MonetizationModel = "svod" | "avod" | "tvod" | "fast";

export interface DeliveryPackageTitleSummary {
  id: number;
  name: string;
  title_type: TitleType;
}

export interface DeliveryPackage {
  id: number;
  name: string;
  slug: string;
  buyer_slug?: string | null;
  deal_date?: string | null;
  delivery_mode: DeliveryMode;
  monetization: MonetizationModel;
  status: PackageStatus;
  profile_id?: number | null;
  profile?: DeliveryProfileSummary | null;
  title_count: number;
  titles: DeliveryPackageTitleSummary[];
  created_at: string;
  updated_at: string;
}

export interface DeliveryProfileSummary {
  id: number;
  slug: string;
  name: string;
  platform: string;
  channel: string;
  version: number;
  description?: string | null;
  enabled: boolean;
}

export interface DeliveryProfile extends DeliveryProfileSummary {
  spec: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export type ValidationFindingStatus = "pass" | "fail" | "skip";
export type PackageValidationSummary = "pass" | "fail" | "incomplete";

export interface ValidationFinding {
  rule_id: string;
  section: string;
  status: ValidationFindingStatus;
  message: string;
  title_id?: number | null;
  title_name?: string | null;
  asset_id?: number | null;
  observed?: string | null;
  expected?: string | null;
}

export interface PackageValidationResponse {
  package_id: number;
  profile_id: number;
  profile_slug: string;
  summary: PackageValidationSummary;
  pass_count: number;
  fail_count: number;
  skip_count: number;
  findings: ValidationFinding[];
}

export interface IngestManifestRule {
  name?: string | null;
  pattern: string;
  use_regex?: boolean;
  asset_type: AssetType;
  status?: AssetStatus;
  language?: string | null;
  resolution?: string | null;
  mime_type?: string | null;
  notes?: string | null;
}

export interface IngestManifest {
  id: number;
  name: string;
  version: number;
  description?: string | null;
  enabled: boolean;
  rules: IngestManifestRule[];
  created_at: string;
  updated_at: string;
}

export interface IngestItemPreview {
  s3_key: string;
  filename: string;
  inferred_asset_type?: AssetType | null;
  language?: string | null;
  resolution?: string | null;
  matched_rule?: string | null;
  media_info?: Record<string, unknown> | null;
  warnings: string[];
}

export interface IngestManifestValidateResponse {
  manifest_id: number;
  source_prefix: string;
  discovered_count: number;
  matched_count: number;
  skipped_count: number;
  items: IngestItemPreview[];
}

export interface IngestItem {
  id: number;
  s3_key: string;
  filename: string;
  inferred_asset_type?: AssetType | null;
  status: IngestItemStatus;
  error_message?: string | null;
  resulting_asset_id?: number | null;
  created_at: string;
  updated_at: string;
}

export interface IngestJob {
  id: number;
  title_id: number;
  manifest_id?: number | null;
  source_prefix: string;
  status: IngestJobStatus;
  dry_run: boolean;
  created_by?: string | null;
  error_message?: string | null;
  discovered_count: number;
  ingested_count: number;
  skipped_count: number;
  failed_count: number;
  started_at?: string | null;
  finished_at?: string | null;
  created_at: string;
  updated_at: string;
  items?: IngestItem[] | null;
}

export interface TitleMetadataImport {
  source: string;
  external_id: string;
  media_type: string;
  title_type: TitleType;
  name: string;
  slug?: string | null;
  synopsis?: string | null;
  short_description?: string | null;
  release_date?: string | null;
  release_year?: number | null;
  rating?: string | null;
  genres?: string | null;
  runtime_minutes?: number | null;
  studio?: string | null;
  licensor?: string | null;
  cast?: string | null;
  crew?: string | null;
  poster_url?: string | null;
  core_metadata?: Record<string, string | null>;
  artwork?: ArtworkItem[];
}

export interface EpisodeHierarchyPreview {
  external_id: string;
  name: string;
  slug: string;
  season_number: number;
  episode_number: number;
  synopsis?: string | null;
  release_date?: string | null;
  runtime_minutes?: number | null;
  still_url?: string | null;
  core_metadata: Record<string, string | null>;
  existing_title_id?: number | null;
  action: "create" | "update";
}

export interface SeasonHierarchyPreview {
  external_id: string;
  name: string;
  slug: string;
  season_number: number;
  synopsis?: string | null;
  release_date?: string | null;
  poster_url?: string | null;
  episode_count: number;
  core_metadata: Record<string, string | null>;
  episodes: EpisodeHierarchyPreview[];
  existing_title_id?: number | null;
  action: "create" | "update";
}

export interface SeriesHierarchyPreview {
  external_id: string;
  name: string;
  slug: string;
  synopsis?: string | null;
  short_description?: string | null;
  release_date?: string | null;
  release_year?: number | null;
  rating?: string | null;
  genres?: string | null;
  runtime_minutes?: number | null;
  studio?: string | null;
  cast?: string | null;
  crew?: string | null;
  poster_url?: string | null;
  core_metadata: Record<string, string | null>;
  seasons: SeasonHierarchyPreview[];
  season_count: number;
  episode_count: number;
  existing_title_id?: number | null;
  action: "create" | "update";
}

export interface SeriesHierarchyApplyResult {
  series: Title;
  season_count: number;
  episode_count: number;
  created_count: number;
  updated_count: number;
}

export interface StorageConfig {
  bucket: string;
  root_prefix: string;
}

export interface StorageFolder {
  name: string;
  prefix: string;
}

export interface StorageObject {
  key: string;
  name: string;
  size_bytes?: number | null;
  last_modified?: string | null;
  etag: string;
  storage_uri: string;
}

export interface StorageBrowse {
  bucket: string;
  root_prefix: string;
  prefix: string;
  folders: StorageFolder[];
  objects: StorageObject[];
  truncated: boolean;
}

export interface StoragePresignUpload {
  key: string;
  storage_uri: string;
  upload_url: string;
  method: string;
  headers: Record<string, string>;
}

export interface PackageUploadPart {
  part_number: number;
  upload_url: string;
  byte_start: number;
  byte_end: number;
}

export interface PackageFilePresign {
  source_path: string;
  relative_path: string;
  key: string;
  storage_uri: string;
  upload_url?: string | null;
  method: string;
  headers: Record<string, string>;
  upload_id?: string | null;
  parts?: PackageUploadPart[] | null;
}

export interface PackagePresign {
  package_name: string;
  prefix: string;
  storage_uri: string;
  files: PackageFilePresign[];
}

export interface StoragePresignDownload {
  download_url: string;
  key: string;
  storage_uri: string;
}

export interface StorageObjectMutation {
  key: string;
  storage_uri: string;
}

export interface MecGenerateResponse {
  title_id: number;
  filename: string;
  storage_uri: string | null;
  content_type: string;
  xml: string;
  stored?: boolean;
  warning?: string | null;
}

// --- Amazon Rekognition Video ---
export type RekognitionFeature = "SEGMENT" | "MODERATION" | "LABELS" | "TEXT" | "FINDING";
export type RekognitionJobStatus = "IN_PROGRESS" | "SUCCEEDED" | "FAILED";
export type PictureQcOutcome = "pending" | "pass" | "warning" | "error";

export interface RekognitionJob {
  asset_id: string;
  feature: RekognitionFeature;
  aws_job_id?: string | null;
  status: RekognitionJobStatus;
  error?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
  video_metadata?: Record<string, unknown> | null;
  audio_metadata?: Record<string, unknown> | null;
}

export interface RekognitionFeatureResult {
  feature: RekognitionFeature;
  status: string;
  aws_job_id?: string | null;
  started: boolean;
  message?: string | null;
}

export interface RekognitionAnalyzeResponse {
  asset_id: number;
  bucket: string;
  key: string;
  warnings: string[];
  results: RekognitionFeatureResult[];
}

export interface RekognitionConsumeResult {
  received: number;
  processed: number;
  deleted: number;
  failed: number;
  messages: string[];
}

export interface RekognitionDetection {
  sk: string;
  feature: RekognitionFeature;
  kind?: string | null;
  name?: string | null;
  confidence?: number | null;
  timestamp_ms?: number | null;
  start_ms?: number | null;
  end_ms?: number | null;
  start_timecode?: string | null;
  end_timecode?: string | null;
  bounding_box?: Record<string, number> | null;
  message?: string | null;
  severity?: string | null;
  rule_id?: string | null;
  evidence?: Record<string, unknown> | null;
  job_id?: string | null;
  created_at?: string | null;
}

export interface PictureQcReport {
  asset_id: number;
  ready: boolean;
  pending_features: string[];
  summary: {
    error: number;
    warning: number;
    info: number;
    outcome: PictureQcOutcome;
  };
  video_metadata?: Record<string, unknown> | null;
  audio_metadata?: Record<string, unknown> | null;
  findings: RekognitionDetection[];
}

export interface IngestionEvent {
  id: number;
  filename: string;
  storage_uri: string;
  object_key: string;
  size_bytes: number | null;
  event_time: string | null;
  version_id: string | null;
  status: "registered" | "failed" | string;
  package_name: string | null;
  package_prefix: string | null;
  error_message: string | null;
  source: string;
}

export interface IngestionScanResult {
  registered: number;
  already_recorded: number;
  skipped: number;
  truncated: boolean;
  continuation_token: string | null;
}

export interface IngestionRetryResult {
  recovered: number;
  remaining: number;
}

export const ARTWORK_TYPES: ArtworkType[] = [
  "poster",
  "backdrop",
  "logo",
  "still",
  "cast_photo",
  "season_poster",
];

export const ARTWORK_LABELS: Record<ArtworkType, string> = {
  poster: "Posters",
  backdrop: "Backdrops",
  logo: "Logos",
  still: "Stills",
  cast_photo: "Cast photos",
  season_poster: "Season posters",
};
