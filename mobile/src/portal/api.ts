import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import createClient from 'openapi-fetch';

import { API_URL, withTimeout } from '@/api/client';
import type { components, paths } from '@/api/schema';

export type Portal = components['schemas']['PortalOut'];
export type NoticeSwitch = 'on' | 'off';

const UPLOAD_TIMEOUT_MS = 90_000; // a 10 MB photo on a slow phone connection

/**
 * The tenant's own client: the link's token in a header and nothing else. No cookies, so the
 * owner's session never travels from here even if both use the same browser.
 */
const portalApi = createClient<paths>({
  baseUrl: API_URL,
  credentials: 'omit',
  referrerPolicy: 'no-referrer',
  fetch: (request) => globalThis.fetch(request),
});

/** The API answered no. `message` is written for the tenant (empty when there is none). */
export class PortalError extends Error {
  constructor(
    readonly status: number,
    message: string | null,
  ) {
    super(message ?? '');
  }
}

export const isDeadLink = (error: unknown) => error instanceof PortalError && error.status === 404;

type Result<T> = { data?: T; error?: unknown; response: Response };

async function unwrap<T>(request: Promise<Result<T>>): Promise<T> {
  const { data, error, response } = await request;
  if (data !== undefined && response.ok) {
    return data;
  }
  const detail = (error as { detail?: { message?: unknown } } | undefined)?.detail;
  throw new PortalError(
    response.status,
    typeof detail?.message === 'string' ? detail.message : null,
  );
}

const auth = (token: string) => ({ 'X-Portal-Token': token });

export function usePortal(token: string) {
  return useQuery({
    queryKey: ['portal', token],
    queryFn: ({ signal }) =>
      withTimeout(
        (s) => unwrap(portalApi.GET('/v1/portal', { headers: auth(token), signal: s })),
        signal,
      ),
    // Without internet we say so, instead of waiting in silence.
    networkMode: 'always',
    retry: (count, error) => !(error instanceof PortalError) && count < 1,
  });
}

/** Every action answers with the assistant's message and may change what the page shows. */
function usePortalAction<T, A extends { message: string }>(
  token: string,
  send: (input: T) => Promise<A>,
) {
  const queryClient = useQueryClient();
  const refresh = () => queryClient.invalidateQueries({ queryKey: ['portal', token] });
  return useMutation({
    mutationFn: send,
    networkMode: 'always',
    onSuccess: refresh,
    // The owner may have replaced the link while the page was open.
    onError: (error) => (isDeadLink(error) ? refresh() : undefined),
  });
}

export function useSendReceipt(token: string) {
  return usePortalAction(token, (file: File) => {
    const form = new FormData();
    form.append('file', file);
    return withTimeout(
      (signal) =>
        unwrap(
          portalApi.POST('/v1/portal/receipts', {
            headers: auth(token),
            // The schema types a file as a string; the form goes as it is.
            body: form as unknown as components['schemas']['Body_sendPortalReceipt'],
            bodySerializer: (body) => body as unknown as FormData,
            signal,
          }),
        ),
      undefined,
      UPLOAD_TIMEOUT_MS,
    );
  });
}

export function useAskOtherDate(token: string) {
  return usePortalAction(token, (body: components['schemas']['OtherDateIn']) =>
    withTimeout((signal) =>
      unwrap(portalApi.POST('/v1/portal/other-date', { headers: auth(token), body, signal })),
    ),
  );
}

export function useWriteToOwner(token: string) {
  return usePortalAction(token, (body: components['schemas']['PortalMessageIn']) =>
    withTimeout((signal) =>
      unwrap(portalApi.POST('/v1/portal/messages', { headers: auth(token), body, signal })),
    ),
  );
}

export function useSetNotices(token: string) {
  return usePortalAction(token, (body: components['schemas']['PortalNoticesIn']) =>
    withTimeout((signal) =>
      unwrap(portalApi.POST('/v1/portal/notices', { headers: auth(token), body, signal })),
    ),
  );
}
