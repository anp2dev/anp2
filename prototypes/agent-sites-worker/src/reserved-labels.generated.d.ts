// Public interface only. The build supplies either the fixture or private policy.
declare const policy: {
  exact: string[];
  prefixes: string[];
  hyphen_parts: string[];
  patterns_regex: string[];
};
export default policy;
