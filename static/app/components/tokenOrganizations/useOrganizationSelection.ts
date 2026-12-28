import {useEffect, useState} from 'react';

import {
  readStorageValue,
  removeStorageValue,
  writeStorageValue,
} from 'sentry/utils/useSessionStorage';

import type {TokenOrganizationOption} from './types';

interface OrganizationSelectionDraft {
  selectedIds: string[];
  userId: string;
}

interface OrganizationSelectionOptions {
  options: TokenOrganizationOption[];
  /** What the user chose before. Null when they haven't chosen yet. */
  savedIds: string[] | null;
  /** Identifies what the organizations are for, so that drafts don't mix. */
  storageKey: string;
  userId: string | undefined;
}

export interface OrganizationSelection {
  isSelectable: (option: TokenOrganizationOption) => boolean;
  onChange: (selectedIds: string[]) => void;
  options: TokenOrganizationOption[];
  /**
   * Keep the selection while the user leaves to sign in. Pass the organization they sign in
   * to, so that it's selected when they come back.
   */
  saveDraft: (organizationId?: string) => void;
  selectedIds: string[];
}

function getStorageKey(storageKey: string) {
  return `token-organizations:${storageKey}`;
}

function readDraft(storageKey: string) {
  return readStorageValue<OrganizationSelectionDraft | null>(
    getStorageKey(storageKey),
    null
  );
}

/** Whether the user left to sign in while choosing organizations, and is back. */
export function hasOrganizationDraft(storageKey: string, userId: string) {
  return readDraft(storageKey)?.userId === userId;
}

/**
 * Tracks the organizations the user selects. It survives leaving the page for an
 * organization's SSO.
 */
export function useOrganizationSelection({
  options,
  savedIds,
  storageKey,
  userId,
}: OrganizationSelectionOptions): OrganizationSelection {
  const key = getStorageKey(storageKey);
  const [selection, setSelection] = useState(() => readDraft(storageKey));

  // The draft is only for the return from signing in, not for later visits.
  useEffect(() => removeStorageValue(key), [key]);

  // An organization that was chosen before can stay without completing SSO again.
  const isSelectable = (option: TokenOrganizationOption) =>
    !option.ssoLoginUrl || !!savedIds?.includes(option.id);

  const current = selection?.userId === userId ? selection?.selectedIds : undefined;
  const wanted = current ?? savedIds ?? options.map(option => option.id);
  const selectedIds = options
    .filter(option => wanted.includes(option.id) && isSelectable(option))
    .map(option => option.id);

  return {
    options,
    isSelectable,
    selectedIds,
    onChange: ids => userId && setSelection({userId, selectedIds: ids}),
    saveDraft: organizationId =>
      writeStorageValue(key, {
        userId,
        selectedIds: organizationId ? [...selectedIds, organizationId] : selectedIds,
      }),
  };
}
