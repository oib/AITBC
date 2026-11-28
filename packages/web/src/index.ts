/**
 * @aitbc/web public surface.
 *
 * package.json `main`/`types` point here — this file is the package entry.
 * Theme primitives come from `@aitbc/theme-provider` (a workspace
 * dependency); import them from there directly.
 */

export { LiveRegion, type LiveRegionProps } from "./components/a11y/LiveRegion";
export { SkipLink, type SkipLinkProps } from "./components/a11y/SkipLink";
export { Button, type ButtonProps } from "./components/ui/Button";
export { usePreferences, type AitbcPreferences } from "./hooks/usePreferences";
export {
  useWalletTheme,
  type WalletThemePreference,
  type UseWalletThemeResult,
} from "./hooks/useWalletTheme";
export { AppearancePanel } from "./settings/AppearancePanel";
