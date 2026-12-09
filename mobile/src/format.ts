// Dominican formats from docs/BRAND.md. Money arrives as a decimal string ("25000.00") and is
// never turned into a float; dates are plain days ("2026-11-01"), never moved by a time zone.

const WEEKDAYS = ['domingo', 'lunes', 'martes', 'miércoles', 'jueves', 'viernes', 'sábado'];
const MONTHS = [
  'enero',
  'febrero',
  'marzo',
  'abril',
  'mayo',
  'junio',
  'julio',
  'agosto',
  'septiembre',
  'octubre',
  'noviembre',
  'diciembre',
];

/** "RD$25,000", or "RD$25,000.50" when there are cents. */
export function formatMoney(amount: string): string {
  const [whole, cents = ''] = amount.split('.');
  const grouped = whole.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  return /[1-9]/.test(cents) ? `RD$${grouped}.${cents.padEnd(2, '0')}` : `RD$${grouped}`;
}

function parts(day: string): { year: number; month: number; date: number } {
  const [year, month, date] = day.split('-').map(Number);
  return { year, month, date };
}

/** "viernes 1 de noviembre" */
export function formatLongDate(day: string): string {
  const { year, month, date } = parts(day);
  const weekday = new Date(Date.UTC(year, month - 1, date)).getUTCDay();
  return `${WEEKDAYS[weekday]} ${date} de ${MONTHS[month - 1]}`;
}

/** "1 nov", with the year when it isn't the current one. */
export function formatShortDate(day: string, today: string): string {
  const { year, month, date } = parts(day);
  const short = `${date} ${MONTHS[month - 1].slice(0, 3)}`;
  return year === parts(today).year ? short : `${short} ${year}`;
}

export function formatDays(days: number): string {
  return days === 1 ? '1 día' : `${days} días`;
}
