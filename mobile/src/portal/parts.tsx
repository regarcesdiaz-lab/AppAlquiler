import type { ReactNode } from 'react';
import { StyleSheet, Text, TextInput, View } from 'react-native';

import { borderWidth, radius, spacing, touch, typography, useThemeColors } from '@/theme';

/** Small pieces of the tenant's page. Forms use the browser's own controls: web only. */

export function Card({ children }: { children: ReactNode }) {
  const colors = useThemeColors();
  return (
    <View style={[styles.card, { backgroundColor: colors.surface, borderColor: colors.border }]}>
      {children}
    </View>
  );
}

export function SectionTitle({ children }: { children: string }) {
  const colors = useThemeColors();
  return (
    <Text
      accessibilityRole="header"
      aria-level={2}
      style={[typography.sectionTitle, { color: colors.text }]}
    >
      {children}
    </Text>
  );
}

export function Muted({ children }: { children: ReactNode }) {
  const colors = useThemeColors();
  return <Text style={[typography.secondary, { color: colors.textMuted }]}>{children}</Text>;
}

/** What happened after an action. Screen readers hear it without moving the focus. */
export function Feedback({ kind, children }: { kind: 'ok' | 'error'; children: string }) {
  const colors = useThemeColors();
  return (
    <View
      role={kind === 'error' ? 'alert' : 'status'}
      accessibilityLiveRegion={kind === 'error' ? 'assertive' : 'polite'}
      style={[
        styles.feedback,
        kind === 'error'
          ? { backgroundColor: colors.surface, borderColor: colors.text }
          : { backgroundColor: colors.brandSoft, borderColor: colors.brandSoft },
      ]}
    >
      <Text style={[typography.body, { color: colors.text }]}>{children}</Text>
    </View>
  );
}

function FieldLabel({ children }: { children: string }) {
  const colors = useThemeColors();
  // The control carries the same label for screen readers.
  return (
    <Text aria-hidden style={[typography.secondaryStrong, { color: colors.text }]}>
      {children}
    </Text>
  );
}

type DateFieldProps = {
  label: string;
  value: string;
  min: string;
  max: string;
  onChange: (day: string) => void;
};

/** The browser's date picker: each phone shows the one its owner knows. */
export function DateField({ label, value, min, max, onChange }: DateFieldProps) {
  const colors = useThemeColors();
  return (
    <View style={styles.field}>
      <FieldLabel>{label}</FieldLabel>
      <input
        type="date"
        aria-label={label}
        value={value}
        min={min}
        max={max}
        onChange={(event) => onChange(event.target.value)}
        style={{
          ...typography.body,
          lineHeight: `${typography.body.lineHeight}px`,
          boxSizing: 'border-box',
          width: '100%',
          minHeight: touch.minSize,
          padding: `${spacing.md}px`,
          borderRadius: radius.control,
          border: `${borderWidth.hairline}px solid ${colors.textMuted}`,
          backgroundColor: colors.surface,
          color: colors.text,
          colorScheme: 'light dark',
        }}
      />
    </View>
  );
}

type TextFieldProps = {
  label: string;
  value: string;
  maxLength: number;
  lines?: number;
  onChangeText: (text: string) => void;
};

export function TextField({ label, value, maxLength, lines = 1, onChangeText }: TextFieldProps) {
  const colors = useThemeColors();
  return (
    <View style={styles.field}>
      <FieldLabel>{label}</FieldLabel>
      <TextInput
        accessibilityLabel={label}
        value={value}
        maxLength={maxLength}
        multiline={lines > 1}
        numberOfLines={lines}
        onChangeText={onChangeText}
        style={[
          typography.body,
          styles.input,
          {
            backgroundColor: colors.surface,
            borderColor: colors.textMuted,
            color: colors.text,
            minHeight: Math.max(touch.minSize, lines * typography.body.lineHeight + spacing.xl),
          },
        ]}
      />
    </View>
  );
}

const styles = StyleSheet.create({
  card: {
    borderWidth: borderWidth.hairline,
    borderRadius: radius.card,
    padding: spacing.lg,
    gap: spacing.md,
  },
  feedback: {
    borderWidth: borderWidth.hairline,
    borderRadius: radius.control,
    padding: spacing.md,
  },
  field: {
    gap: spacing.xs,
  },
  input: {
    borderWidth: borderWidth.hairline,
    borderRadius: radius.control,
    padding: spacing.md,
  },
});
