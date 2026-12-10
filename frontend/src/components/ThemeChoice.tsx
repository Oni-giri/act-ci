import { setTheme, THEME_LABELS, THEMES, useTheme } from "../lib/theme";
import { Segmented } from "../omakase";

/** Light, dark or the system's theme (lib/theme.ts). */
export function ThemeChoice() {
  const { choice } = useTheme();
  return (
    <div className="act-theme">
      <span className="act-theme-label" aria-hidden="true">
        Theme
      </span>
      <Segmented
        label="Theme"
        value={choice}
        onChange={setTheme}
        options={THEMES.map((key) => ({ key, label: THEME_LABELS[key] }))}
      />
    </div>
  );
}
