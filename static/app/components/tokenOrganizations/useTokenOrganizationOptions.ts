import {useInfiniteQuery} from '@tanstack/react-query';
import sortBy from 'lodash/sortBy';
import {useStore} from 'zustand';

import {ConfigStore} from 'sentry/stores/configStore';
import {useFetchAllPages} from 'sentry/utils/api/apiFetch';
import {apiOptions} from 'sentry/utils/api/apiOptions';

import type {TokenOrganizationOption} from './types';

/**
 * The organizations the user can choose from. Undefined while they load, and while choosing
 * organizations is off.
 */
export function useTokenOrganizationOptions() {
  const sentryUrl = useStore(ConfigStore, state => state.links.sentryUrl);
  const isEnabled = useStore(ConfigStore, state =>
    state.features.has('api:token-organizations')
  );
  const result = useInfiniteQuery({
    ...apiOptions.asInfinite<TokenOrganizationOption[]>()('/organizations/', {
      host: sentryUrl, // The control silo has the organizations of every region.
      query: {expand: 'ssoLoginUrl', query: 'status:active', per_page: 100},
      staleTime: 0,
    }),
    enabled: isEnabled,
    retry: false,
  });
  useFetchAllPages({result, enabled: isEnabled});

  // A partial list would leave out organizations that start selected.
  const isComplete = isEnabled && result.isSuccess && !result.hasNextPage;
  return {
    options: isComplete
      ? sortBy(
          result.data.pages.flatMap(page => page.json),
          option => option.name.toLowerCase()
        )
      : undefined,
    isPending: isEnabled && !isComplete && !result.isError,
    isError: result.isError,
    refetch: result.refetch,
  };
}
