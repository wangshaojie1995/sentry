import {useLocation} from 'react-router';
import {useMutation} from '@tanstack/react-query';

import {logout} from 'sentry/actionCreators/account';
import {useApi} from 'sentry/utils/useApi';

/** Signs the user out and brings them back to the current page after they sign in. */
export function useSignInAgain() {
  const api = useApi({persistInFlight: true});
  const {pathname, search} = useLocation();
  const next = encodeURIComponent(`${pathname}${search}`);

  return useMutation({
    mutationFn: () => logout(api, {redirectUrl: `/auth/login/?next=${next}`}),
  });
}
