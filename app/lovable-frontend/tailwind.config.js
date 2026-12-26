/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        ink: {
          950: "#050506",
          900: "#0b0b0d",
          800: "#131316",
          700: "#1c1c21",
          600: "#2a2a31",
        },
      },
      keyframes: {
        pulseBar: {
          "0%,100%": { opacity: "0.6" },
          "50%": { opacity: "1" },
        },
      },
      animation: {
        pulseBar: "pulseBar 1.2s ease-in-out infinite",
      },
    },
  },
  plugins: [],
};
