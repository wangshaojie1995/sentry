import type {User} from 'sentry/types/user';

type ThemeVariantDark = User['options']['themeVariantDark'];

/**
 * The dark palette to set as `data-theme-dark` on <html>, or undefined for the
 * default dark theme. The server renders the same rule in react_page.py.
 */
export function getThemeDark(
  themeVariantDark: ThemeVariantDark,
  organizationFeatures: readonly string[] | undefined
): Exclude<NonNullable<ThemeVariantDark>, 'default'> | undefined {
  if (
    !organizationFeatures?.includes('theme-variants') ||
    themeVariantDark === 'default'
  ) {
    return undefined;
  }
  return themeVariantDark;
}
