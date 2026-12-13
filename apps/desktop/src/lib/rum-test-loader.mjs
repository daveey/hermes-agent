import { registerHooks } from 'node:module'
registerHooks({ resolve(specifier, context, next) {
  return next(specifier === './http-metric-routes' ? './http-metric-routes.ts' : specifier, context)
} })
