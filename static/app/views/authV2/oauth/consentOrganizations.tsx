import {LinkButton} from '@sentry/scraps/button';
import {Flex, Stack} from '@sentry/scraps/layout';
import {Text} from '@sentry/scraps/text';

import {
  getSsoUrl,
  OrganizationPicker,
} from 'sentry/components/tokenOrganizations/organizationPicker';
import {
  useOrganizationSelection,
  type OrganizationSelection,
} from 'sentry/components/tokenOrganizations/useOrganizationSelection';
import {t} from 'sentry/locale';

import {OrganizationConsentCard} from './organizationConsentCard';
import type {
  AuthorizationConsent,
  ChosenOrganizations,
  DeviceConsent,
  OAuthApplication,
  OAuthOrganization,
} from './types';
import {useOAuthOrganization} from './useOAuthOrganization';

interface UseConsentOrganizationsOptions {
  application: OAuthApplication | undefined;
  consent: AuthorizationConsent | DeviceConsent | undefined;
  /** Changes when the user has to select an application's only organization again. */
  consentKey: string | undefined;
  storageKey: string;
  userId: string | undefined;
}

/** Tracks the organizations that the user gives an application. */
export function useConsentOrganizations({
  application,
  consent,
  consentKey,
  storageKey,
  userId,
}: UseConsentOrganizationsOptions) {
  const available = consent?.tokenOrganizations;
  const selection = useOrganizationSelection({
    options: available?.options ?? [],
    savedIds: available?.selectedIds ?? null,
    storageKey,
    userId,
  });
  const {organization, onChange} = useOAuthOrganization(
    consent?.organizationOptions ?? [],
    consentKey,
    selection.wantedIds?.[0]
  );

  if (application?.requiresOrgLevelAccess) {
    const ssoLoginUrl = available?.options.find(
      option => option.id === organization?.id
    )?.ssoLoginUrl;
    const saveDraft = () => organization && selection.saveDraft([organization.id]);
    return {
      single: organization && {
        organization,
        organizations: consent?.organizationOptions ?? [],
        onChange,
        saveDraft,
        ssoLoginUrl,
      },
      canApprove: !!organization && !ssoLoginUrl,
      chosen: {selectedOrganizationId: organization?.id} as ChosenOrganizations,
      saveDraft,
    };
  }

  return {
    selection: available ? selection : undefined,
    canApprove: true,
    chosen: (available
      ? {organizationIds: selection.selectedIds}
      : {}) as ChosenOrganizations,
    saveDraft: () => selection.saveDraft(),
  };
}

interface ConsentOrganizationsProps {
  disabled: boolean;
  returnTo: string;
  selection?: OrganizationSelection;
  /** The organization of an application that only gets one. */
  single?: {
    onChange: (organizationId: string) => void;
    organization: OAuthOrganization;
    organizations: OAuthOrganization[];
    saveDraft: () => void;
    ssoLoginUrl?: string | null;
  };
}

export function ConsentOrganizations({
  disabled,
  returnTo,
  selection,
  single,
}: ConsentOrganizationsProps) {
  if (single) {
    return (
      <Stack gap="sm">
        <Text as="p" size="sm" variant="muted" align="left">
          {t('With access to…')}
        </Text>
        <OrganizationConsentCard
          organization={single.organization}
          organizations={single.organizations}
          disabled={disabled}
          onChange={single.onChange}
        />
        {single.ssoLoginUrl && (
          <Flex align="center" justify="between" gap="lg" padding="0 lg">
            <Text size="sm">{t('This organization requires SSO.')}</Text>
            <LinkButton
              size="xs"
              variant="primary"
              disabled={disabled}
              href={getSsoUrl(single.ssoLoginUrl, returnTo)}
              onClick={single.saveDraft}
            >
              {t('Continue with SSO')}
            </LinkButton>
          </Flex>
        )}
      </Stack>
    );
  }

  if (!selection || selection.options.length === 0) {
    return null;
  }

  return (
    <Stack gap="sm">
      <Text as="p" size="sm" variant="muted" align="left">
        {t('With access to…')}
      </Text>
      <OrganizationPicker selection={selection} returnTo={returnTo} disabled={disabled} />
    </Stack>
  );
}
