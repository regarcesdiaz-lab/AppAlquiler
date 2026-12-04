import { useLocalSearchParams } from 'expo-router';
import { useLayoutEffect } from 'react';

import { PortalScreen } from '@/portal/PortalScreen';

// The link is personal: search engines must not list it and no other site may learn it.
// In production the hosting also sends these as headers (README, Pendientes).
const META = { robots: 'noindex, nofollow', referrer: 'no-referrer' };

/** The tenant's page. No owner code, no session: only the token of the link. */
export default function PortalRoute() {
  const { token } = useLocalSearchParams<{ token: string }>();

  useLayoutEffect(() => {
    document.title = 'Mi cuenta';
    const tags = Object.entries(META).map(([name, content]) => {
      const tag = document.createElement('meta');
      tag.name = name;
      tag.content = content;
      document.head.appendChild(tag);
      return tag;
    });
    return () => tags.forEach((tag) => tag.remove());
  }, []);

  return <PortalScreen token={token} />;
}
