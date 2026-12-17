export const MINUTE = 60;
export const HOUR = 60 * MINUTE;
export const DAY = 24 * HOUR;
const MiB = 1024 ** 2;
const GiB = 1024 * MiB;
export const limits = {
  tiers: [
    { file_bytes: 100 * MiB, tray_bytes: 500 * MiB, live_bytes_per_key: 500 * MiB,
      max_files: 20, max_expiry_seconds: 7 * DAY, trays_per_day: 5 },
    { file_bytes: 2 * GiB, tray_bytes: 4 * GiB, live_bytes_per_key: 4 * GiB,
      max_files: 20, max_expiry_seconds: 30 * DAY, trays_per_day: 20 },
  ],
  global_live_bytes: 5_000_000_000,
  global_daily_upload_bytes: 2 * GiB,
  min_expiry_seconds: HOUR,
  max_chunk_bytes: 64 * MiB,
  min_multichunk_bytes: 256 * 1024,
  max_chunks_per_file: 40,
  max_recipients: 100,
  max_pickups_per_file: 1000,
  perimeter_per_minute: 60,
  key_per_minute: 60,
  global_live_files: 4000,
  d1_admission_rows_per_day: 11_640,
  r2_class_a_per_day: 20_000,
  r2_class_b_per_day: 200_000,
  upload_token_seconds: DAY,
  passphrase_attempts_per_hour: 5,
  passphrase_iterations: 6000,
  eligibility_min_posts: 3,
  eligibility_min_age_seconds: DAY,
  auth_window_seconds: 120,
  auth_future_seconds: 30,
  private_retention_seconds: 90 * DAY,
  public_media_min_tier: 1,
};
// Keep in sync with the reserved lane in migration 0008.
export const d1CleanupRowsPerDay = 3_363;
export const minPassphraseLength = 20;
export const maxPassphraseLength = 256;
export const placementPaused = "Tray placement and uploads are temporarily paused. Retry later.";

export const ioLease = 20 * 60;
export const ioTimeout = 15 * 60 * 1000;
export const relayBase = "https://anp2.com/api";
