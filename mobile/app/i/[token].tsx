import { Redirect } from 'expo-router';

/** The tenant never installs the app: their page only exists on the web ([token].web.tsx). */
export default function PortalOnlyOnTheWeb() {
  return <Redirect href="/" />;
}
