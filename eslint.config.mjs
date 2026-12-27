import js from '@eslint/js';
import { defineConfig } from 'eslint/config';
import tseslint from 'typescript-eslint';
import prettierRecommended from 'eslint-plugin-prettier/recommended';
import globals from 'globals';
import jupyterPlugin from '@jupyter/eslint-plugin';

export default defineConfig([
  {
    ignores: [
      'node_modules',
      'dist',
      'coverage',
      '**/*.js',
      '**/*.d.ts',
      '.venv',
      'tests',
      '**/__tests__',
      'ui-tests',
      // Scratch trees, ignored by .gitignore and .prettierignore too. Nothing
      // here is on tsconfig's include list, so any .ts that lands in one is a
      // parsing error rather than a lint result.
      'tmp',
      'graphify-out'
    ]
  },
  js.configs.recommended,
  tseslint.configs.recommended,
  {
    plugins: {
      jupyter: jupyterPlugin
    }
  },
  jupyterPlugin.configs.recommended,
  {
    files: ['**/*.ts', '**/*.tsx'],
    languageOptions: {
      globals: {
        ...globals.browser,
        ...globals.es2015,
        ...globals.node
      },
      parserOptions: {
        project: 'tsconfig.json',
        sourceType: 'module'
      }
    },
    rules: {
      '@typescript-eslint/naming-convention': [
        'error',
        {
          selector: 'interface',
          format: ['PascalCase'],
          custom: {
            regex: '^I[A-Z]',
            match: true
          }
        }
      ],
      '@typescript-eslint/no-unused-vars': [
        'warn',
        {
          args: 'after-used',
          argsIgnorePattern: '^_',
          varsIgnorePattern: '^_',
          caughtErrorsIgnorePattern: '^_'
        }
      ],
      '@typescript-eslint/no-explicit-any': 'off',
      '@typescript-eslint/no-namespace': 'off',
      '@typescript-eslint/no-use-before-define': 'off',
      '@typescript-eslint/quotes': [
        'error',
        'single',
        { avoidEscape: true, allowTemplateLiterals: false }
      ],
      curly: ['error', 'all'],
      eqeqeq: 'error',
      'prefer-arrow-callback': 'error',
      // Activation needs these imports before the application starts, so
      // deferring them would delay startup.
      'jupyter/prefer-lazy-imports': [
        'warn',
        {
          ignoreImports: [
            './core/callback',
            './core/icons',
            './core/panel',
            './core/request',
            './providers'
          ]
        }
      ]
    }
  },
  {
    // Provider labels and titles are build-time data: scripts/generate-schema.mjs
    // imports the compiled descriptors under plain Node, where no translator
    // exists, and those strings reach the user through the generated settings
    // schema.
    files: ['src/providers/*.ts'],
    rules: {
      'jupyter/no-untranslated-string': 'off'
    }
  },
  {
    // Build-time scripts (the settings-schema generator) run under plain Node,
    // not in the browser bundle, so they get Node's globals rather than the
    // browser ones the TypeScript sources are checked against.
    files: ['**/*.mjs'],
    languageOptions: {
      globals: {
        ...globals.node
      }
    }
  },
  prettierRecommended
]);
