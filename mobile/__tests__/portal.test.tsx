import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, userEvent, waitFor } from '@testing-library/react-native';
import type { ReactNode } from 'react';
import { SafeAreaProvider } from 'react-native-safe-area-context';

import type { Portal } from '@/portal/api';
import { PortalScreen } from '@/portal/PortalScreen';

const TOKEN = 'a-token-that-is-only-for-tests';
const OWNER = 'Inversiones Rodríguez';

const OVERDUE: Portal = {
  tone: 'tu',
  first_name: 'María',
  owner_name: OWNER,
  assistant_name: 'Lucía',
  apartment: 'Apto 3B, Residencial Sol',
  state: 'overdue',
  amount_due: '25000.00',
  days_late: 22,
  next_amount: '25000.00',
  next_due_on: '2026-11-01',
  promise_date: null,
  accounts: [
    {
      bank_name: 'Banco Popular',
      account_type: 'Cuenta de ahorros',
      account_number: '7801234567',
      holder_name: 'Carmen Rodríguez',
    },
  ],
  payments: [{ amount: '25000.50', paid_on: '2026-10-02' }],
  notices: 'on',
  today: '2026-11-23',
  max_other_date: '2027-01-22',
};
const UP_TO_DATE: Portal = {
  ...OVERDUE,
  state: 'paid',
  amount_due: '0.00',
  days_late: 0,
  next_due_on: '2026-12-01',
};
const TO_CONFIRM: Portal = { ...OVERDUE, state: 'pending_confirmation' };

const mockPick = jest.fn<void, ['camera' | 'files', (file: File) => void]>();
const mockCanTakePhoto = jest.fn(() => false);
jest.mock('@/portal/files', () => ({
  MAX_FILE_BYTES: 10 * 1024 * 1024,
  canTakePhoto: () => mockCanTakePhoto(),
  pickReceipt: (source: 'camera' | 'files', onPick: (file: File) => void) =>
    mockPick(source, onPick),
  useFileDrop: () => false,
}));

const metrics = {
  frame: { x: 0, y: 0, width: 375, height: 812 },
  insets: { top: 0, left: 0, right: 0, bottom: 0 },
};

function Providers({ children }: { children: ReactNode }) {
  const client = new QueryClient({
    defaultOptions: { queries: { gcTime: Infinity }, mutations: { gcTime: Infinity } },
  });
  return (
    <QueryClientProvider client={client}>
      <SafeAreaProvider initialMetrics={metrics}>{children}</SafeAreaProvider>
    </QueryClientProvider>
  );
}

type Answer = { status: number; body: unknown };
const answer = (body: unknown, status = 200): Answer => ({ status, body });
const refusal = (status: number, message: string) =>
  answer({ detail: { code: 'x', message } }, status);

/** A small fake API: the page, and what each action answers. */
let page: Answer;
let actions: Record<string, Answer | Error>;
const fetchMock = jest.fn<Promise<Response>, [Request]>();
const path = (request: Request) => new URL(request.url).pathname;

beforeEach(() => {
  page = answer(OVERDUE);
  actions = {};
  mockPick.mockReset();
  mockCanTakePhoto.mockReturnValue(false);
  fetchMock.mockReset();
  fetchMock.mockImplementation(async (request) => {
    const result = path(request) === '/v1/portal' ? page : actions[path(request)];
    if (result instanceof Error) {
      throw result;
    }
    return new Response(JSON.stringify(result.body), {
      status: result.status,
      headers: { 'Content-Type': 'application/json' },
    });
  });
  globalThis.fetch = fetchMock as unknown as typeof fetch;
});

const open = () => render(<PortalScreen token={TOKEN} />, { wrapper: Providers });
const press = (name: string) =>
  userEvent.setup().press(screen.getByRole('button', { name, includeHiddenElements: true }));
const sent = (to: string) => fetchMock.mock.calls.map(([r]) => r).filter((r) => path(r) === to);
const photo = (size = 1000) => ({ name: 'recibo.jpg', type: 'image/jpeg', size }) as File;

// -- what the tenant sees ------------------------------------------------------------------------

test('overdue: the balance and the facts, without threats', async () => {
  await open();

  expect(await screen.findByText('Hola, María')).toBeOnTheScreen();
  expect(screen.getByText('Apto 3B, Residencial Sol')).toBeOnTheScreen();
  expect(screen.getByText('Atrasado')).toHaveStyle({ color: '#B42318' });
  expect(screen.getByTestId('status-chip')).toHaveStyle({ backgroundColor: '#FEF3F2' });
  expect(screen.getByText('Balance pendiente')).toBeOnTheScreen();
  expect(screen.getByText('RD$25,000')).toBeOnTheScreen();
  expect(
    screen.getByText(
      'Venció el domingo 1 de noviembre, hace 22 días. Si ya pagaste, sube el comprobante para que quede registrado.',
    ),
  ).toBeOnTheScreen();
  expect(screen.getByText('7801234567')).toBeOnTheScreen();
  expect(screen.getByText('RD$25,000.50')).toBeOnTheScreen();
  expect(screen.getByText('2 oct')).toBeOnTheScreen();
  expect(
    screen.getByText('Te atiende Lucía, asistente de Inversiones Rodríguez.'),
  ).toBeOnTheScreen();
  expect(screen.getByText('Este enlace es personal: no lo compartas.')).toBeOnTheScreen();
});

test('the token travels in a header, never in the URL, and without cookies', async () => {
  await open();
  await screen.findByText('Hola, María');

  const [request] = sent('/v1/portal');
  expect(request.headers.get('X-Portal-Token')).toBe(TOKEN);
  expect(request.url).not.toContain(TOKEN);
  expect(request.credentials).toBe('omit');
});

test('a formal assistant says usted everywhere', async () => {
  page = answer({ ...OVERDUE, tone: 'usted' });
  await open();

  expect(await screen.findByText('Saludos, María')).toBeOnTheScreen();
  expect(screen.getByText(/Si ya pagó, suba el comprobante/)).toBeOnTheScreen();
  expect(screen.getByText('Sus pagos confirmados')).toBeOnTheScreen();
  expect(
    screen.getByText('Le atiende Lucía, asistente de Inversiones Rodríguez.'),
  ).toBeOnTheScreen();
  expect(screen.getByText('Este enlace es personal: no lo comparta.')).toBeOnTheScreen();
});

test('up to date: what comes next, and no other date to ask for', async () => {
  page = answer(UP_TO_DATE);
  await open();

  expect(await screen.findByText('Al día')).toHaveStyle({ color: '#067647' });
  expect(screen.getByText('Próximo pago')).toBeOnTheScreen();
  expect(screen.getByText('Vence el martes 1 de diciembre.')).toBeOnTheScreen();
  expect(screen.queryByRole('button', { name: 'Pagaré en otra fecha' })).toBeNull();
});

test('a receipt that waits for the owner', async () => {
  page = answer(TO_CONFIRM);
  await open();

  expect(await screen.findByText('Por confirmar')).toHaveStyle({ color: '#B54708' });
  expect(
    screen.getByText(
      'Recibimos tu comprobante. Inversiones Rodríguez lo confirma cuando lo revise.',
    ),
  ).toBeOnTheScreen();
});

test('an agreed date, and the rent that is due today', async () => {
  page = answer({ ...OVERDUE, state: 'promise', promise_date: '2026-11-27' });
  const first = await open();
  expect(await screen.findByText('Acordado para el 27 nov')).toBeOnTheScreen();
  expect(screen.getByText('Acordaste pagar el viernes 27 de noviembre.')).toBeOnTheScreen();
  await first.unmount();

  page = answer({ ...OVERDUE, state: 'upcoming', days_late: 0, next_due_on: '2026-11-23' });
  await open();
  expect(await screen.findByText('Vence hoy')).toBeOnTheScreen();
});

test('without accounts it says how to find out', async () => {
  page = answer({ ...OVERDUE, accounts: [], payments: [] });
  await open();

  expect(
    await screen.findByText(
      'Inversiones Rodríguez todavía no ha registrado sus cuentas. Escríbele para saber cómo pagar.',
    ),
  ).toBeOnTheScreen();
  expect(
    screen.getByText('Aquí verás tus pagos cuando queden confirmados.'),
  ).toBeOnTheScreen();
});

test('a link that no longer works says what to do, and nothing else', async () => {
  page = refusal(404, 'Este enlace ya no funciona. Pídele uno nuevo a tu propietario.');
  await open();

  expect(await screen.findByText('Este enlace ya no funciona')).toBeOnTheScreen();
  expect(screen.getByText('Pídele uno nuevo a tu propietario.')).toBeOnTheScreen();
  expect(screen.queryByRole('button')).toBeNull();
  expect(fetchMock).toHaveBeenCalledTimes(1); // a refusal isn't retried
});

// -- receipts ------------------------------------------------------------------------------------

test('uploads a receipt, shows the answer and the new state', async () => {
  actions['/v1/portal/receipts'] = answer({ message: 'Gracias, María. Recibimos tu comprobante.' }, 201);
  mockPick.mockImplementation((_source, onPick) => onPick(photo()));
  await open();
  await screen.findByText('Atrasado');
  page = answer(TO_CONFIRM);

  await press('Subir comprobante');

  expect(await screen.findByText('Gracias, María. Recibimos tu comprobante.')).toBeOnTheScreen();
  expect(await screen.findByText('Por confirmar')).toBeOnTheScreen();
  expect(mockPick).toHaveBeenCalledWith('files', expect.any(Function)); // no camera on a computer
  expect(sent('/v1/portal/receipts')).toHaveLength(1);
});

test('on a phone it offers the camera and the files', async () => {
  mockCanTakePhoto.mockReturnValue(true);
  await open();
  await screen.findByText('Atrasado');

  await press('Subir comprobante');
  await press('Tomar foto');
  expect(mockPick).toHaveBeenLastCalledWith('camera', expect.any(Function));
  await press('Elegir archivo');
  expect(mockPick).toHaveBeenLastCalledWith('files', expect.any(Function));
  await press('Volver');
  expect(screen.getByRole('button', { name: 'Subir comprobante' })).toBeOnTheScreen();
});

test('a refused file shows why and lets the tenant choose another', async () => {
  const why = 'No pude abrir ese archivo. Envíame la foto (JPG o PNG) o el PDF del comprobante.';
  actions['/v1/portal/receipts'] = refusal(422, why);
  mockPick.mockImplementation((_source, onPick) => onPick(photo()));
  await open();
  await screen.findByText('Atrasado');

  await press('Subir comprobante');

  expect(await screen.findByText(why)).toBeOnTheScreen();
  expect(screen.getByRole('button', { name: 'Subir comprobante' })).toBeOnTheScreen();
  expect(screen.queryByRole('button', { name: 'Intentar de nuevo' })).toBeNull();
});

test('without internet it keeps the file to try again', async () => {
  actions['/v1/portal/receipts'] = new TypeError('Network request failed');
  mockPick.mockImplementation((_source, onPick) => onPick(photo()));
  await open();
  await screen.findByText('Atrasado');

  await press('Subir comprobante');
  expect(
    await screen.findByText('No pudimos conectar. Revisa tu internet e inténtalo de nuevo.'),
  ).toBeOnTheScreen();

  actions['/v1/portal/receipts'] = answer({ message: 'Gracias, María.' }, 201);
  await press('Intentar de nuevo');
  expect(await screen.findByText('Gracias, María.')).toBeOnTheScreen();
  expect(mockPick).toHaveBeenCalledTimes(1);
});

test('a file over 10 MB is not even uploaded', async () => {
  mockPick.mockImplementation((_source, onPick) => onPick(photo(10 * 1024 * 1024 + 1)));
  await open();
  await screen.findByText('Atrasado');

  await press('Subir comprobante');

  expect(await screen.findByText(/Ese archivo pasa de 10 MB/)).toBeOnTheScreen();
  expect(sent('/v1/portal/receipts')).toHaveLength(0);
});

test('a link replaced while the page was open', async () => {
  actions['/v1/portal/receipts'] = refusal(404, 'Este enlace ya no funciona.');
  mockPick.mockImplementation((_source, onPick) => onPick(photo()));
  await open();
  await screen.findByText('Atrasado');
  page = refusal(404, 'Este enlace ya no funciona.');

  await press('Subir comprobante');

  expect(await screen.findByText('Pídele uno nuevo a tu propietario.')).toBeOnTheScreen();
  expect(screen.queryByText('RD$25,000')).toBeNull();
});

// -- another date, messages and notices ----------------------------------------------------------

test('asks for another date', async () => {
  actions['/v1/portal/other-date'] = answer({ message: 'Recibido. Le avisamos.' }, 201);
  await open();
  await screen.findByText('Atrasado');

  await press('Pagaré en otra fecha');
  await press('Proponer fecha');
  expect(await screen.findByText('Elige el día en que vas a pagar.')).toBeOnTheScreen();

  await fireEvent(screen.getByLabelText('Fecha de pago'), 'change', {
    target: { value: '2026-11-27' },
  });
  await press('Proponer fecha');

  expect(await screen.findByText('Recibido. Le avisamos.')).toBeOnTheScreen();
  const [request] = sent('/v1/portal/other-date');
  expect(await request.json()).toEqual({ date: '2026-11-27', note: null });
});

test('writes to the owner', async () => {
  actions['/v1/portal/messages'] = answer({ message: 'Recibido. Se lo pasamos.' }, 201);
  await open();
  await screen.findByText('Atrasado');

  await press('Escribir al propietario');
  await userEvent.setup().type(screen.getByLabelText('Tu mensaje'), 'Se dañó la bomba');
  await press('Mandar mensaje');

  expect(await screen.findByText('Recibido. Se lo pasamos.')).toBeOnTheScreen();
  const [request] = sent('/v1/portal/messages');
  expect(await request.json()).toEqual({ text: 'Se dañó la bomba' });
});

test('stopping the notices asks first', async () => {
  actions['/v1/portal/notices'] = answer({ message: 'Listo, María.', notices: 'off' });
  await open();
  await screen.findByText('Atrasado');

  await press('Dejar de recibir avisos');
  expect(screen.getByText('¿Dejar de recibir avisos?')).toBeOnTheScreen();
  expect(sent('/v1/portal/notices')).toHaveLength(0);

  await press('Seguir recibiendo avisos');
  expect(screen.queryByText('¿Dejar de recibir avisos?')).toBeNull();
  expect(sent('/v1/portal/notices')).toHaveLength(0);

  await press('Dejar de recibir avisos');
  page = answer({ ...OVERDUE, notices: 'off' });
  await press('Sí, dejar de recibirlos');

  expect(await screen.findByText('Listo, María.')).toBeOnTheScreen();
  await waitFor(() =>
    expect(screen.getByRole('button', { name: 'Volver a recibir avisos' })).toBeOnTheScreen(),
  );
  expect(await sent('/v1/portal/notices')[0].json()).toEqual({ state: 'off' });
});
