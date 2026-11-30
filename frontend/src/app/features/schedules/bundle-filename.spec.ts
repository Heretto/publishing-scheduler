import { collisionWarning, previewBundleFilename, templateError, unknownTokens } from './bundle-filename';

describe('bundle filename helpers', () => {
  describe('unknownTokens / templateError', () => {
    it('accepts every supported token', () => {
      expect(templateError('{document}{ditaval}{schedule}{scenario}{locale}{date}{timestamp}{job_id}')).toBeNull();
    });
    it('names unknown tokens once, in order', () => {
      expect(unknownTokens('{b}{document}{a}{b}')).toEqual(['b', 'a']);
      expect(templateError('WI_{docment}')).toBe('Unknown token: {docment}');
    });
    it('rejects unmatched braces', () => {
      expect(templateError('WI_{document')).toContain('Unmatched');
      expect(templateError('WI_document}')).toContain('Unmatched');
    });
    it('treats an empty template as fine', () => {
      expect(templateError('')).toBeNull();
    });
  });

  describe('previewBundleFilename', () => {
    it('fills tokens with examples and adds .zip', () => {
      expect(previewBundleFilename('AcmeDocs_{document}')).toBe('AcmeDocs_MyMap.zip');
    });
    it('does not double the .zip extension', () => {
      expect(previewBundleFilename('a_{document}.zip')).toBe('a_MyMap.zip');
    });
    it('replaces unsafe characters and blocks path tricks', () => {
      const out = previewBundleFilename('a b/../{document}');
      expect(out).not.toMatch(/[ /\\]/);
      expect(out).not.toContain('..');
    });
    it('is empty for an empty or invalid template', () => {
      expect(previewBundleFilename('')).toBe('');
      expect(previewBundleFilename('{nope}')).toBe('');
    });
  });

  describe('collisionWarning', () => {
    it('warns when {document} is missing', () => {
      expect(collisionWarning('AcmeDocs')).toContain('{document}');
      expect(collisionWarning('WI_{timestamp}')).toContain('overwrites');
    });
    it('stays quiet when {document} is present, the template is empty, or it is invalid', () => {
      expect(collisionWarning('WI_{document}')).toBeNull();
      expect(collisionWarning('')).toBeNull();
      expect(collisionWarning('{nope}')).toBeNull();
    });
  });
});
