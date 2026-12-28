import {useQuery} from '@tanstack/react-query';

import {apiOptions} from 'sentry/utils/api/apiOptions';
import {RequestError} from 'sentry/utils/requestError/requestError';

import type {TokenOrganizationOption} from './types';

/**
 * The organizations the user can choose from. The request fails with a 404 while choosing
 * organizations is off.
 */
export function useTokenOrganizationOptions() {
  const {data, error, isPending, refetch} = useQuery({
    ...apiOptions.as<{organizations: TokenOrganizationOption[]}>()(
      '/token-organizations/',
      {staleTime: 0}
    ),
    retry: false,
  });
  return {
    options: data?.organizations,
    isPending,
    isError: !!error && !(error instanceof RequestError && error.status === 404),
    refetch,
  };
}
