/* Only needed on the laptop, after using a NEW utility class in a template. Rebuild static/tw.css with:
   npx tailwindcss@3.4.19 -c tailwind.config.js -o static/tw.css --minify */
const RGB = (v) => `rgb(var(--${v}) / <alpha-value>)`;
module.exports = {
  content: [__dirname + '/templates/**/*.html'],
  theme: { extend: {
    colors: {
      bg: RGB('paper'), card: RGB('sheet'), card2: RGB('sheet-2'), card3: RGB('sheet-3'),
      edge: RGB('rule'), edge2: RGB('rule-soft'),
      accent: RGB('acc-text'), accent2: RGB('acc-text'), ink: RGB('ink'), ink2: RGB('ink-2'), dim: RGB('muted'), faint: RGB('faint'),
      ok: RGB('ok'), warn: RGB('warn'), bad: RGB('bad'), violet: RGB('acc-text'), wa: RGB('wa')
    },
    fontFamily: { sans: ['var(--font)'] },
    borderRadius: { none: '0', DEFAULT: '12px', sm: '8px', md: '10px', lg: '14px', xl: '18px', '2xl': '22px', '3xl': '28px', full: '999px' }
  } }
};
