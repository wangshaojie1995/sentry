import {Alert} from '@sentry/scraps/alert';
import {Button} from '@sentry/scraps/button';

import {t} from 'sentry/locale';

interface SignInAgainAlertProps {
  onSignIn: () => void;
  busy?: boolean;
}

export function SignInAgainAlert({onSignIn, busy}: SignInAgainAlertProps) {
  return (
    <Alert
      variant="warning"
      trailingItems={
        <Button size="xs" busy={busy} onClick={onSignIn}>
          {t('Sign in again')}
        </Button>
      }
    >
      {t("Confirm it's you to continue. Your changes will still be here.")}
    </Alert>
  );
}
