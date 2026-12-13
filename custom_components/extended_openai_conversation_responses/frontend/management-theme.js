export const MANAGEMENT_THEME = `:host {
  --eoc-page-gap:24px;
  --eoc-peer-gap:16px;
  --eoc-row-gap:12px;
  --eoc-control-height:42px;
  --eoc-control-radius:9px;
  --eoc-surface:var(--card-background-color);
  --eoc-supporting-surface:color-mix(in srgb,var(--secondary-background-color) 28%,var(--eoc-surface));
  --eoc-muted-text:color-mix(in srgb,var(--primary-text-color) 75%,var(--secondary-text-color));
  --eoc-accent-text:color-mix(in srgb,var(--primary-text-color) 80%,var(--primary-color));
  --eoc-success-text:color-mix(in srgb,var(--primary-text-color) 80%,var(--success-color,#0f9d58));
  --eoc-error-text:color-mix(in srgb,var(--primary-text-color) 80%,var(--error-color,#db4437));
  --eoc-action-background:light-dark(color-mix(in srgb,var(--primary-color) 47%,#000),color-mix(in srgb,var(--primary-color) 72%,#fff));
  --eoc-action-text:light-dark(#fff,#000);
  --eoc-error-background:color-mix(in srgb,var(--error-color,#db4437) 67%,#000);
}`;
