import config from "../vite.config.ts";

export default {
  ...config,
  envDir: false,
  test: { ...config.test, include: ["bench/*.test.tsx"] },
};
