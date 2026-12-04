import { Pressable, StyleSheet, Text } from 'react-native';

import { borderWidth, radius, spacing, touch, typography, useThemeColors } from '@/theme';

type Props = {
  label: string;
  onPress: () => void;
  disabled?: boolean;
  accessibilityLabel?: string;
  accessibilityHint?: string;
};

/** Any action that isn't the main one of the screen. */
export function SecondaryButton({
  label,
  onPress,
  disabled = false,
  accessibilityLabel = label,
  accessibilityHint,
}: Props) {
  const colors = useThemeColors();
  return (
    <Pressable
      accessibilityRole="button"
      accessibilityLabel={accessibilityLabel}
      accessibilityHint={accessibilityHint}
      accessibilityState={{ disabled }}
      disabled={disabled}
      onPress={onPress}
      style={({ pressed }) => [
        styles.button,
        {
          backgroundColor: pressed ? colors.brandSoft : colors.surface,
          borderColor: colors.brand,
          opacity: disabled ? 0.5 : 1,
        },
      ]}
    >
      <Text style={[typography.bodyStrong, styles.label, { color: colors.brand }]}>{label}</Text>
    </Pressable>
  );
}

const styles = StyleSheet.create({
  button: {
    minHeight: touch.minSize,
    borderRadius: radius.control,
    borderWidth: borderWidth.hairline,
    paddingHorizontal: spacing.lg,
    paddingVertical: spacing.md,
    alignItems: 'center',
    justifyContent: 'center',
  },
  label: {
    textAlign: 'center',
  },
});
