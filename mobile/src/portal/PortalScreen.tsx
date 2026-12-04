import { useState } from 'react';
import {
  ActivityIndicator,
  ScrollView,
  StyleSheet,
  Text,
  useWindowDimensions,
  View,
} from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';

import { PrimaryButton } from '@/components/PrimaryButton';
import { SecondaryButton } from '@/components/SecondaryButton';
import { StatusChip } from '@/components/StatusChip';
import { TextButton } from '@/components/TextButton';
import { formatLongDate, formatMoney, formatShortDate } from '@/format';
import {
  borderWidth,
  layout,
  radius,
  spacing,
  tabularNumbers,
  typography,
  useThemeColors,
} from '@/theme';

import {
  isDeadLink,
  PortalError,
  useAskOtherDate,
  usePortal,
  useSendReceipt,
  useSetNotices,
  useWriteToOwner,
  type Portal,
} from './api';
import { canTakePhoto, MAX_FILE_BYTES, pickReceipt, useFileDrop } from './files';
import { Card, DateField, Feedback, Muted, SectionTitle, TextField } from './parts';
import { balanceView, textsFor, type PortalTexts } from './texts';

type Props = { page: Portal; token: string; t: PortalTexts };

/** What went wrong and what to do; the API's own message when it has one. */
function errorText(error: unknown, t: PortalTexts): string {
  if (error instanceof PortalError) {
    return error.message || t.failed;
  }
  return `No pudimos conectar. ${t.offline}`;
}

export function PortalScreen({ token }: { token: string }) {
  const colors = useThemeColors();
  const portal = usePortal(token);

  let content;
  if (isDeadLink(portal.error)) {
    // Even with the page already on screen: the owner replaced the link.
    content = <Message title="Este enlace ya no funciona" body="Pídele uno nuevo a tu propietario." />;
  } else if (portal.data) {
    content = <PortalPage page={portal.data} token={token} t={textsFor(portal.data.tone)} />;
  } else if (portal.isError) {
    content = (
      <Message
        title="No pudimos abrir tu cuenta"
        body={errorText(portal.error, textsFor('tu'))}
        action={{
          label: portal.isFetching ? 'Abriendo…' : 'Intentar de nuevo',
          disabled: portal.isFetching,
          onPress: () => void portal.refetch(),
        }}
      />
    );
  } else {
    content = (
      <View style={styles.centered} role="status">
        <ActivityIndicator color={colors.brand} />
        <Text style={[typography.body, { color: colors.textMuted }]}>Abriendo tu cuenta…</Text>
      </View>
    );
  }
  return (
    <SafeAreaView style={[styles.safeArea, { backgroundColor: colors.bg }]}>
      <ScrollView contentContainerStyle={styles.scroll} keyboardShouldPersistTaps="handled">
        {content}
      </ScrollView>
    </SafeAreaView>
  );
}

function Message({
  title,
  body,
  action,
}: {
  title: string;
  body: string;
  action?: { label: string; disabled: boolean; onPress: () => void };
}) {
  const colors = useThemeColors();
  return (
    <View style={[styles.narrow, styles.messageTop]}>
      <Card>
        <Text
          accessibilityRole="header"
          aria-level={1}
          style={[typography.sectionTitle, { color: colors.text }]}
        >
          {title}
        </Text>
        <Text style={[typography.body, { color: colors.textMuted }]}>{body}</Text>
        {action ? <PrimaryButton {...action} /> : null}
      </Card>
    </View>
  );
}

function PortalPage({ page, token, t }: Props) {
  const colors = useThemeColors();
  const wide = useWindowDimensions().width >= layout.desktopBreakpoint;

  const header = (
    <View style={styles.header}>
      <Text
        accessibilityRole="header"
        aria-level={1}
        style={[typography.screenTitle, { color: colors.text }]}
      >
        {t.greeting(page.first_name)}
      </Text>
      <Text style={[typography.body, { color: colors.textMuted }]}>{page.apartment}</Text>
    </View>
  );
  const balance = <BalanceCard page={page} token={token} t={t} />;
  const accounts = <Accounts page={page} t={t} />;
  const contact = <Contact page={page} token={token} t={t} />;
  const payments = <Payments page={page} t={t} />;
  const footer = <Footer page={page} token={token} t={t} />;

  if (wide) {
    return (
      <View style={styles.wide}>
        {header}
        <View style={styles.columns}>
          <View style={styles.column}>
            {balance}
            {contact}
          </View>
          <View style={styles.column}>
            {accounts}
            {payments}
          </View>
        </View>
        {footer}
      </View>
    );
  }
  return (
    <View style={styles.narrow}>
      {header}
      {balance}
      {accounts}
      {contact}
      {payments}
      {footer}
    </View>
  );
}

// -- balance and receipt -------------------------------------------------------------------------

function BalanceCard({ page, token, t }: Props) {
  const colors = useThemeColors();
  const view = balanceView(page);
  return (
    <Card>
      <StatusChip tone={view.chip.tone} label={view.chip.label} />
      <View>
        <Muted>{view.label}</Muted>
        <Text style={[typography.amount, tabularNumbers, { color: colors.text }]}>
          {formatMoney(view.amount)}
        </Text>
      </View>
      <Text style={[typography.body, { color: colors.text }]}>{view.detail}</Text>
      <UploadReceipt token={token} t={t} />
    </Card>
  );
}

function UploadReceipt({ token, t }: { token: string; t: PortalTexts }) {
  const colors = useThemeColors();
  const receipt = useSendReceipt(token);
  const [choosing, setChoosing] = useState(false);
  const [tooBig, setTooBig] = useState(false);
  const [withCamera] = useState(canTakePhoto);

  const send = (file: File) => {
    if (receipt.isPending) {
      return;
    }
    setChoosing(false);
    receipt.reset();
    // The server checks it too; this saves the tenant's data plan.
    const big = file.size > MAX_FILE_BYTES;
    setTooBig(big);
    if (!big) {
      receipt.mutate(file);
    }
  };
  const dragging = useFileDrop(send);

  const canRetry =
    receipt.variables !== undefined &&
    receipt.isError &&
    !(receipt.error instanceof PortalError && receipt.error.status < 500);

  return (
    <View
      style={[
        styles.group,
        dragging && [styles.drop, { borderColor: colors.brand, backgroundColor: colors.brandSoft }],
      ]}
    >
      {receipt.isSuccess ? <Feedback kind="ok">{receipt.data.message}</Feedback> : null}
      {tooBig ? <Feedback kind="error">{t.tooBig}</Feedback> : null}
      {receipt.isError ? <Feedback kind="error">{errorText(receipt.error, t)}</Feedback> : null}
      {canRetry && receipt.variables ? (
        <SecondaryButton
          label="Intentar de nuevo"
          accessibilityHint="Sube el mismo archivo otra vez"
          onPress={() => send(receipt.variables)}
        />
      ) : null}

      {receipt.isPending ? (
        <View style={styles.row} role="status">
          <ActivityIndicator color={colors.brand} />
          <Text style={[typography.body, styles.shrink, { color: colors.text }]}>
            Subiendo el comprobante…
          </Text>
        </View>
      ) : choosing ? (
        <>
          <Muted>{t.uploadHint}</Muted>
          <PrimaryButton label="Tomar foto" onPress={() => pickReceipt('camera', send)} />
          <SecondaryButton label="Elegir archivo" onPress={() => pickReceipt('files', send)} />
          <TextButton label="Volver" onPress={() => setChoosing(false)} />
        </>
      ) : (
        <>
          <PrimaryButton
            label={receipt.isSuccess ? 'Subir otro comprobante' : t.uploadReceipt}
            accessibilityHint={t.uploadHint}
            onPress={() => (withCamera ? setChoosing(true) : pickReceipt('files', send))}
          />
          {withCamera ? null : <Muted>{t.dropHint}</Muted>}
        </>
      )}
    </View>
  );
}

// -- how to pay ----------------------------------------------------------------------------------

function Accounts({ page, t }: { page: Portal; t: PortalTexts }) {
  return (
    <Card>
      <SectionTitle>{t.howToPay}</SectionTitle>
      {page.accounts.length === 0 ? (
        <Muted>{t.noAccounts(page.owner_name)}</Muted>
      ) : (
        page.accounts.map((account, index) => (
          <Account
            key={`${account.bank_name}-${account.account_number}`}
            account={account}
            divided={index > 0}
            t={t}
          />
        ))
      )}
    </Card>
  );
}

function Account({
  account,
  divided,
  t,
}: {
  account: Portal['accounts'][number];
  divided: boolean;
  t: PortalTexts;
}) {
  const colors = useThemeColors();
  const [copied, setCopied] = useState<boolean | null>(null);

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(account.account_number);
      setCopied(true);
    } catch {
      setCopied(false); // an old browser, or a page without https
    }
  };

  return (
    <View style={[styles.account, divided && [styles.divided, { borderColor: colors.border }]]}>
      <Text style={[typography.bodyStrong, { color: colors.text }]}>{account.bank_name}</Text>
      <Muted>
        {account.account_type} · {account.holder_name}
      </Muted>
      <View style={[styles.spread, styles.accountNumber]}>
        <Text
          selectable
          style={[typography.bodyStrong, tabularNumbers, styles.shrink, { color: colors.text }]}
        >
          {account.account_number}
        </Text>
        <TextButton
          label={copied ? 'Copiado' : 'Copiar'}
          accessibilityLabel={
            copied ? 'Número copiado' : `Copiar el número de cuenta de ${account.bank_name}`
          }
          onPress={() => void copy()}
        />
      </View>
      {copied === false ? <Feedback kind="error">{t.copyFailed}</Feedback> : null}
    </View>
  );
}

// -- another date and messages -------------------------------------------------------------------

function Contact({ page, token, t }: Props) {
  const otherDate = useAskOtherDate(token);
  const message = useWriteToOwner(token);
  const [open, setOpen] = useState<'date' | 'message' | null>(null);
  const [answer, setAnswer] = useState<string | null>(null);

  const start = (form: 'date' | 'message') => {
    setAnswer(null);
    otherDate.reset();
    message.reset();
    setOpen(form);
  };
  const done = (text: string) => {
    setOpen(null);
    setAnswer(text);
  };
  const back = () => setOpen(null);

  if (open === 'date') {
    return (
      <OtherDateForm
        page={page}
        t={t}
        busy={otherDate.isPending}
        error={otherDate.isError ? errorText(otherDate.error, t) : null}
        onBack={back}
        onSend={(date, note) =>
          otherDate.mutate({ date, note }, { onSuccess: (data) => done(data.message) })
        }
      />
    );
  }
  if (open === 'message') {
    return (
      <MessageForm
        page={page}
        t={t}
        busy={message.isPending}
        error={message.isError ? errorText(message.error, t) : null}
        onBack={back}
        onSend={(text) => message.mutate({ text }, { onSuccess: (data) => done(data.message) })}
      />
    );
  }
  return (
    <View style={styles.group}>
      {answer ? <Feedback kind="ok">{answer}</Feedback> : null}
      {page.amount_due !== '0.00' ? (
        <SecondaryButton label={t.otherDate} onPress={() => start('date')} />
      ) : null}
      <SecondaryButton label="Escribir al propietario" onPress={() => start('message')} />
    </View>
  );
}

type FormProps = {
  page: Portal;
  t: PortalTexts;
  busy: boolean;
  error: string | null;
  onBack: () => void;
};

function OtherDateForm({
  page,
  t,
  busy,
  error,
  onBack,
  onSend,
}: FormProps & { onSend: (date: string, note: string | null) => void }) {
  const [date, setDate] = useState('');
  const [note, setNote] = useState('');
  const [problem, setProblem] = useState<string | null>(null);

  const submit = () => {
    if (!date) {
      setProblem(t.dateMissing);
    } else if (date < page.today || date > page.max_other_date) {
      setProblem(t.dateOutOfRange(formatLongDate(page.max_other_date)));
    } else {
      setProblem(null);
      onSend(date, note.trim() || null);
    }
  };
  const shown = problem ?? error;

  return (
    <Card>
      <SectionTitle>{t.otherDateTitle}</SectionTitle>
      <Muted>{t.otherDateHelp(page.owner_name)}</Muted>
      <DateField
        label="Fecha de pago"
        value={date}
        min={page.today}
        max={page.max_other_date}
        onChange={setDate}
      />
      <TextField label={t.noteLabel} value={note} maxLength={300} lines={2} onChangeText={setNote} />
      {shown ? <Feedback kind="error">{shown}</Feedback> : null}
      <SecondaryButton
        label={busy ? 'Enviando…' : t.askDate}
        disabled={busy}
        onPress={submit}
      />
      <TextButton label="Volver" disabled={busy} onPress={onBack} />
    </Card>
  );
}

function MessageForm({
  page,
  t,
  busy,
  error,
  onBack,
  onSend,
}: FormProps & { onSend: (text: string) => void }) {
  const [text, setText] = useState('');
  const [empty, setEmpty] = useState(false);

  const submit = () => {
    setEmpty(!text.trim());
    if (text.trim()) {
      onSend(text.trim());
    }
  };
  const shown = empty ? t.messageMissing : error;

  return (
    <Card>
      <SectionTitle>{t.writeTitle(page.owner_name)}</SectionTitle>
      <TextField
        label={t.messageLabel}
        value={text}
        maxLength={1000}
        lines={4}
        onChangeText={setText}
      />
      {shown ? <Feedback kind="error">{shown}</Feedback> : null}
      <SecondaryButton
        label={busy ? 'Enviando…' : t.sendMessage}
        disabled={busy}
        onPress={submit}
      />
      <TextButton label="Volver" disabled={busy} onPress={onBack} />
    </Card>
  );
}

// -- confirmed payments --------------------------------------------------------------------------

function Payments({ page, t }: { page: Portal; t: PortalTexts }) {
  const colors = useThemeColors();
  return (
    <Card>
      <SectionTitle>{t.payments}</SectionTitle>
      {page.payments.length === 0 ? <Muted>{t.noPayments}</Muted> : null}
      {page.payments.map((payment, index) => (
        <View
          key={`${payment.paid_on}-${index}`}
          style={[
            styles.spread,
            styles.payment,
            index > 0 && [styles.divided, { borderColor: colors.border }],
          ]}
        >
          <Text style={[typography.body, { color: colors.textMuted }]}>
            {formatShortDate(payment.paid_on, page.today)}
          </Text>
          <Text style={[typography.bodyStrong, tabularNumbers, { color: colors.text }]}>
            {formatMoney(payment.amount)}
          </Text>
        </View>
      ))}
    </Card>
  );
}

// -- who answers, and stopping the notices -------------------------------------------------------

function Footer({ page, token, t }: Props) {
  const notices = useSetNotices(token);
  const [asking, setAsking] = useState(false);

  const set = (state: 'on' | 'off') =>
    notices.mutate({ state }, { onSuccess: () => setAsking(false) });

  return (
    <View style={styles.footer}>
      <Muted>{t.servedBy(page.assistant_name, page.owner_name)}</Muted>
      <Muted>{t.personal}</Muted>
      {notices.isSuccess ? <Feedback kind="ok">{notices.data.message}</Feedback> : null}
      {notices.isError ? <Feedback kind="error">{errorText(notices.error, t)}</Feedback> : null}

      {asking ? (
        <Card>
          <SectionTitle>{t.stopTitle}</SectionTitle>
          <Muted>{t.stopBody(page.owner_name)}</Muted>
          <SecondaryButton
            label="Seguir recibiendo avisos"
            disabled={notices.isPending}
            onPress={() => setAsking(false)}
          />
          <TextButton
            label={notices.isPending ? 'Guardando…' : 'Sí, dejar de recibirlos'}
            disabled={notices.isPending}
            onPress={() => set('off')}
          />
        </Card>
      ) : page.notices === 'on' ? (
        <View style={styles.start}>
          <TextButton
            label="Dejar de recibir avisos"
            onPress={() => {
              notices.reset();
              setAsking(true);
            }}
          />
        </View>
      ) : page.notices === 'off' ? (
        <>
          {notices.isSuccess ? null : <Muted>{t.noticesOff}</Muted>}
          <View style={styles.start}>
            <TextButton
              label={notices.isPending ? 'Guardando…' : 'Volver a recibir avisos'}
              disabled={notices.isPending}
              onPress={() => set('on')}
            />
          </View>
        </>
      ) : null}
    </View>
  );
}

const styles = StyleSheet.create({
  safeArea: {
    flex: 1,
  },
  scroll: {
    padding: spacing.lg,
    paddingBottom: spacing.xxxl,
  },
  narrow: {
    width: '100%',
    maxWidth: layout.readingMaxWidth,
    alignSelf: 'center',
    gap: spacing.lg,
  },
  wide: {
    width: '100%',
    maxWidth: layout.wideMaxWidth,
    alignSelf: 'center',
    gap: spacing.xl,
    paddingTop: spacing.xl,
  },
  columns: {
    flexDirection: 'row',
    alignItems: 'flex-start',
    gap: spacing.xl,
  },
  column: {
    flex: 1,
    gap: spacing.lg,
  },
  messageTop: {
    paddingTop: spacing.xxl,
  },
  centered: {
    alignItems: 'center',
    gap: spacing.md,
    paddingVertical: spacing.xxxl,
  },
  header: {
    gap: spacing.xs,
  },
  group: {
    gap: spacing.md,
  },
  // The margin gives back what the padding takes: nothing moves while a file is dragged.
  drop: {
    borderWidth: borderWidth.hairline,
    borderRadius: radius.control,
    padding: spacing.sm - borderWidth.hairline,
    margin: -spacing.sm,
  },
  row: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: spacing.md,
  },
  shrink: {
    flexShrink: 1,
  },
  spread: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: spacing.md,
  },
  account: {
    gap: spacing.xs,
  },
  divided: {
    borderTopWidth: borderWidth.hairline,
    paddingTop: spacing.md,
  },
  accountNumber: {
    marginRight: -spacing.md,
  },
  payment: {
    flexWrap: 'wrap',
  },
  // A text button has padding for the finger: pull it so its words line up with the rest.
  start: {
    alignItems: 'flex-start',
    marginLeft: -spacing.md,
  },
  footer: {
    gap: spacing.sm,
  },
});
