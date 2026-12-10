import {useEffect, useId, useRef, useState, type ComponentProps} from 'react';
import {useQuery} from '@tanstack/react-query';

import {Alert} from '@sentry/scraps/alert';
import {Button} from '@sentry/scraps/button';
import {Stack} from '@sentry/scraps/layout';
import {Heading, Text} from '@sentry/scraps/text';

import {OverrideOrDefault} from 'sentry/components/overrideOrDefault';
import {t} from 'sentry/locale';
import type {User} from 'sentry/types/user';
import {apiOptions} from 'sentry/utils/api/apiOptions';
import type {ApiQueryKey} from 'sentry/utils/api/apiQueryKey';
import {RequestError} from 'sentry/utils/requestError/requestError';
import {getSignupPreviewCaptcha} from 'sentry/views/authV2/authRegister/getSignupPreviewCaptcha';

import {OAuthAuthentication} from './oauthAuthentication';

type Props = Omit<ComponentProps<typeof OAuthAuthentication>, 'onCreateAccount'>;

const SignupForm = OverrideOrDefault({overrideName: 'component:signup-form'});

export function OAuthAccountFlow({
  authConfig,
  isPreparingConsent,
  onAuthenticated,
  returnTo,
}: Props) {
  const signupConfig = getSignupPreviewCaptcha(authConfig.signupCaptcha);
  const [step, setStep] = useState<
    'sign-in' | 'register' | 'verify-email' | 'signup-complete'
  >('sign-in');
  const needsVerification = step === 'verify-email';
  const isCompletingSignup = needsVerification || step === 'signup-complete';
  const signupSessionKey = useId();
  const hasResumedSignup = useRef(false);
  const signupSessionOptions = apiOptions.as<User>()('/auth/', {
    staleTime: 0,
    allowAuthError: true,
  });
  const queryKey: ApiQueryKey = signupSessionOptions.queryKey;
  const signupSession = useQuery({
    ...signupSessionOptions,
    // Scope this check to the signup flow so it uses the browser's current session.
    queryKey: [...queryKey, {signupSessionKey}] as const,
    enabled: isCompletingSignup,
    refetchOnWindowFocus: true,
    retry: false,
  });

  const signedUpUser =
    isCompletingSignup && signupSession.isSuccess && !signupSession.isFetching
      ? signupSession.data
      : undefined;

  useEffect(() => {
    if (!signedUpUser || hasResumedSignup.current) {
      return;
    }

    hasResumedSignup.current = true;
    onAuthenticated({user: signedUpUser, nextUri: returnTo}, authConfig);
  }, [authConfig, onAuthenticated, returnTo, signedUpUser]);

  const backToSignIn = (
    <Button variant="link" size="zero" onClick={() => setStep('sign-in')}>
      {t('Back to sign in')}
    </Button>
  );

  if (isCompletingSignup) {
    // The session endpoint returns 400 while the browser is still signed out.
    const isAwaitingVerification =
      needsVerification &&
      signupSession.error instanceof RequestError &&
      signupSession.error.status === 400;
    const checkingMessage = needsVerification
      ? t('Checking email verification…')
      : t('Checking your sign-in…');
    const pendingMessage = needsVerification
      ? t(
          'Your registration is pending email verification. Open the link in your email in this browser, then return to this tab.'
        )
      : null;

    return (
      <Stack gap="lg" align="start">
        <Heading as="h2" size="lg">
          {needsVerification ? t('Check your email') : t('Account created')}
        </Heading>
        <Text as="p" role="status" size="sm" variant="muted">
          {signupSession.isFetching || signedUpUser ? checkingMessage : pendingMessage}
        </Text>
        {signupSession.isError &&
          !signupSession.isFetching &&
          !isAwaitingVerification && (
            <Alert role="alert" variant="danger">
              {t(
                'Could not check your sign-in. Switch away and return to this tab to retry.'
              )}
            </Alert>
          )}
        {!signedUpUser && backToSignIn}
      </Stack>
    );
  }

  if (step === 'register' && signupConfig) {
    return (
      <Stack gap="lg">
        <Heading as="h2" size="lg">
          {t('Create your account')}
        </Heading>
        <SignupForm
          onComplete={result =>
            setStep('pendingVerification' in result ? 'verify-email' : 'signup-complete')
          }
          signupCaptcha={signupConfig}
          secondaryAction={backToSignIn}
        />
      </Stack>
    );
  }

  return (
    <Stack gap="lg">
      <Text as="p" size="sm" variant="muted" align="left">
        {t('Sign in to authorize this application…')}
      </Text>
      <OAuthAuthentication
        authConfig={authConfig}
        isPreparingConsent={isPreparingConsent}
        onAuthenticated={onAuthenticated}
        returnTo={returnTo}
        onCreateAccount={signupConfig ? () => setStep('register') : undefined}
      />
    </Stack>
  );
}
