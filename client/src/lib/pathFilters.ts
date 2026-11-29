// What a repository path is, mirroring `classify_path` in server/app/services/path_classifier.py:
// primary code, or tests, examples, docs or generated output.

export type PathCategory = 'primary' | 'test' | 'example' | 'docs' | 'generated';

const DIR_CATEGORIES: Record<Exclude<PathCategory, 'primary'>, string[]> = {
  test: ['test', 'tests', '__tests__', '__mocks__', 'spec', 'specs', 'e2e', 'testdata', 'test-data',
    'testing-data', 'fixture', 'fixtures', 'benchmark', 'benchmarks', 'benches', 'bench',
    'playwright', 'cypress'],
  example: ['example', 'examples', 'sample', 'samples', 'demo', 'demos', 'playground', 'playgrounds',
    'cookbook', 'tutorial', 'tutorials'],
  docs: ['doc', 'docs', 'documentation', 'docs_src', 'docs-src', 'website'],
  generated: ['__generated__', 'generated', 'gen-src'],
};
const DIR_LOOKUP = new Map<string, PathCategory>(
  Object.entries(DIR_CATEGORIES).flatMap(([cat, names]) => names.map(n => [n, cat as PathCategory])),
);

const LOCKFILES = new Set([
  'package-lock.json', 'npm-shrinkwrap.json', 'yarn.lock', 'pnpm-lock.yaml', 'bun.lockb', 'bun.lock',
  'poetry.lock', 'uv.lock', 'pdm.lock', 'pipfile.lock', 'cargo.lock', 'gemfile.lock', 'composer.lock',
  'go.sum', 'flake.lock', 'packages.lock.json', 'gradle.lockfile',
]);
const GENERATED_FILE_RE = new RegExp(
  '(\\.gen\\.[cm]?[jt]sx?|\\.generated\\.\\w+|_pb2(_grpc)?\\.pyi?|\\.pb\\.(go|cc|h)|_grpc\\.pb\\.(go|cc|h)' +
  '|\\.pb\\.gw\\.go|_pb\\.[jt]s|_grpc_pb\\.[jt]s|\\.min\\.(js|css|mjs)|[-.]bundle\\.js|\\.g\\.dart|\\.freezed\\.dart' +
  '|_generated\\.\\w+|\\.designer\\.cs)$',
  'i',
);
const TEST_FILE_RE = new RegExp(
  '(^test_.+\\.py$|.+_test\\.py$|^conftest\\.py$|.+_test\\.go$|.+\\.(test|spec)\\.[cm]?[jt]sx?$' +
  '|.+(Test|Tests|IT|Spec)\\.(java|kt|scala)$|.+_spec\\.rb$|.+_test\\.rb$|.+Test\\.php$' +
  '|.+_tests?\\.(rs|cc|cpp|c)$|^test_.+\\.(cc|cpp|c)$)',
);
const EXAMPLE_FILE_RE = /.+\.stories\.[cm]?[jt]sx?$/;

export function classifyPath(path: string): PathCategory {
  const parts = path.replace(/\\/g, '/').replace(/^\/+|\/+$/g, '').split('/');
  const name = parts[parts.length - 1] || '';
  if (!name) return 'primary';
  if (LOCKFILES.has(name.toLowerCase()) || GENERATED_FILE_RE.test(name)) return 'generated';
  // The outermost categorised directory decides (`examples/app/tests/x.py` is an example).
  for (const seg of parts.slice(0, -1)) {
    const cat = DIR_LOOKUP.get(seg.toLowerCase());
    if (cat) return cat;
  }
  if (TEST_FILE_RE.test(name)) return 'test';
  if (EXAMPLE_FILE_RE.test(name)) return 'example';
  return 'primary';
}

/** Tests, examples and docs: hidden by default, like in the call graph. */
export function isSecondaryPath(path: string): boolean {
  const cat = classifyPath(path);
  return cat === 'test' || cat === 'example' || cat === 'docs';
}
