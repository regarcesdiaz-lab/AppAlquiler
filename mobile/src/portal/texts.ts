import { formatDays, formatLongDate, formatShortDate } from '@/format';
import type { StatusTone } from '@/theme';

import type { Portal } from './api';

type Tone = Portal['tone'];

const TU = {
  greeting: (name: string) => `Hola, ${name}`,
  uploadReceipt: 'Subir comprobante',
  uploadHint: 'Sube la foto o el PDF de la transferencia o el depósito.',
  dropHint: 'También puedes arrastrar el archivo a esta página.',
  tooBig: 'Ese archivo pasa de 10 MB. Prueba con una foto o un PDF más pequeño.',
  ifPaid: 'Si ya pagaste, sube el comprobante para que quede registrado.',
  reviewing: (owner: string) => `Recibimos tu comprobante. ${owner} lo confirma cuando lo revise.`,
  agreed: (date: string) => `Acordaste pagar el ${date}.`,
  howToPay: 'Datos para pagar',
  noAccounts: (owner: string) =>
    `${owner} todavía no ha registrado sus cuentas. Escríbele para saber cómo pagar.`,
  copyFailed: 'No se pudo copiar. Mantén presionado el número para copiarlo.',
  otherDate: 'Pagaré en otra fecha',
  otherDateTitle: '¿Qué día vas a pagar?',
  otherDateHelp: (owner: string) => `Le pasamos la fecha a ${owner}, que decide si la acepta.`,
  noteLabel: '¿Quieres agregar algo? (opcional)',
  askDate: 'Proponer fecha',
  dateMissing: 'Elige el día en que vas a pagar.',
  dateOutOfRange: (last: string) => `Elige un día de hoy en adelante, hasta el ${last}.`,
  writeTitle: (owner: string) => `Escríbele a ${owner}`,
  messageLabel: 'Tu mensaje',
  messageMissing: 'Escribe tu mensaje.',
  sendMessage: 'Mandar mensaje',
  payments: 'Tus pagos confirmados',
  noPayments: 'Aquí verás tus pagos cuando queden confirmados.',
  servedBy: (assistant: string, owner: string) => `Te atiende ${assistant}, asistente de ${owner}.`,
  personal: 'Este enlace es personal: no lo compartas.',
  stopTitle: '¿Dejar de recibir avisos?',
  stopBody: (owner: string) =>
    `Ya no te llegarán recordatorios ni recibos de ${owner}. Este enlace sigue funcionando y puedes volver a activarlos aquí cuando quieras.`,
  noticesOff: 'Tienes los avisos desactivados.',
  offline: 'Revisa tu internet e inténtalo de nuevo.',
  failed: 'Algo falló de nuestro lado. Inténtalo de nuevo en unos minutos.',
};

const USTED: typeof TU = {
  greeting: (name) => `Saludos, ${name}`,
  uploadReceipt: 'Subir comprobante',
  uploadHint: 'Suba la foto o el PDF de la transferencia o el depósito.',
  dropHint: 'También puede arrastrar el archivo a esta página.',
  tooBig: 'Ese archivo pasa de 10 MB. Pruebe con una foto o un PDF más pequeño.',
  ifPaid: 'Si ya pagó, suba el comprobante para que quede registrado.',
  reviewing: (owner) => `Recibimos su comprobante. ${owner} lo confirma cuando lo revise.`,
  agreed: (date) => `Acordó pagar el ${date}.`,
  howToPay: 'Datos para pagar',
  noAccounts: (owner) =>
    `${owner} todavía no ha registrado sus cuentas. Escríbale para saber cómo pagar.`,
  copyFailed: 'No se pudo copiar. Mantenga presionado el número para copiarlo.',
  otherDate: 'Pagaré en otra fecha',
  otherDateTitle: '¿Qué día va a pagar?',
  otherDateHelp: (owner) => `Le pasamos la fecha a ${owner}, que decide si la acepta.`,
  noteLabel: '¿Desea agregar algo? (opcional)',
  askDate: 'Proponer fecha',
  dateMissing: 'Elija el día en que va a pagar.',
  dateOutOfRange: (last) => `Elija un día de hoy en adelante, hasta el ${last}.`,
  writeTitle: (owner) => `Escríbale a ${owner}`,
  messageLabel: 'Su mensaje',
  messageMissing: 'Escriba su mensaje.',
  sendMessage: 'Mandar mensaje',
  payments: 'Sus pagos confirmados',
  noPayments: 'Aquí verá sus pagos cuando queden confirmados.',
  servedBy: (assistant, owner) => `Le atiende ${assistant}, asistente de ${owner}.`,
  personal: 'Este enlace es personal: no lo comparta.',
  stopTitle: '¿Dejar de recibir avisos?',
  stopBody: (owner) =>
    `Ya no le llegarán recordatorios ni recibos de ${owner}. Este enlace sigue funcionando y puede volver a activarlos aquí cuando desee.`,
  noticesOff: 'Tiene los avisos desactivados.',
  offline: 'Revise su internet e inténtelo de nuevo.',
  failed: 'Algo falló de nuestro lado. Inténtelo de nuevo en unos minutos.',
};

export type PortalTexts = typeof TU;

export const textsFor = (tone: Tone): PortalTexts => (tone === 'usted' ? USTED : TU);

export type BalanceView = {
  chip: { tone: StatusTone; label: string };
  label: string;
  amount: string;
  detail: string;
};

/** The same facts for every tenant, said with respect: no threats, no blame. */
export function balanceView(page: Portal): BalanceView {
  const t = textsFor(page.tone);
  const due = formatLongDate(page.next_due_on);
  const owes = page.amount_due !== '0.00';
  const base = owes
    ? { label: 'Balance pendiente', amount: page.amount_due }
    : { label: 'Próximo pago', amount: page.next_amount };

  switch (page.state) {
    case 'overdue':
      return {
        ...base,
        chip: { tone: 'overdue', label: 'Atrasado' },
        detail: `Venció el ${due}, hace ${formatDays(page.days_late)}. ${t.ifPaid}`,
      };
    case 'pending_confirmation':
      return {
        ...base,
        chip: { tone: 'pending_confirmation', label: 'Por confirmar' },
        detail: t.reviewing(page.owner_name),
      };
    case 'promise':
      if (page.promise_date) {
        return {
          ...base,
          chip: {
            tone: 'promise',
            label: `Acordado para el ${formatShortDate(page.promise_date, page.today)}`,
          },
          detail: t.agreed(formatLongDate(page.promise_date)),
        };
      }
      break;
    case 'upcoming':
      return page.next_due_on === page.today
        ? { ...base, chip: { tone: 'upcoming', label: 'Vence hoy' }, detail: t.ifPaid }
        : {
            ...base,
            chip: {
              tone: 'upcoming',
              label: `Vence el ${formatShortDate(page.next_due_on, page.today)}`,
            },
            detail: `Vence el ${due}.`,
          };
  }
  return { ...base, chip: { tone: 'paid', label: 'Al día' }, detail: `Vence el ${due}.` };
}
