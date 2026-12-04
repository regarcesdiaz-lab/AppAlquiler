import { useEffect, useRef, useState } from 'react';

// The browser's own file controls: the portal only exists on the web.

export const MAX_FILE_BYTES = 10 * 1024 * 1024;
const RECEIPT_TYPES = 'image/jpeg,image/png,application/pdf';

/** Phones and tablets. A computer ignores `capture` and would open the same file window. */
export function canTakePhoto(): boolean {
  return typeof window.matchMedia === 'function' && window.matchMedia('(pointer: coarse)').matches;
}

/** Opens the camera or the file window. Must run inside the tap. Nothing happens on cancel. */
export function pickReceipt(source: 'camera' | 'files', onPick: (file: File) => void): void {
  const input = document.createElement('input');
  input.type = 'file';
  if (source === 'camera') {
    input.accept = 'image/*';
    input.setAttribute('capture', 'environment');
  } else {
    input.accept = RECEIPT_TYPES;
  }
  // Safari on iPhone only reports the choice of an input that is in the page.
  input.hidden = true;
  document.body.appendChild(input);
  input.addEventListener('cancel', () => input.remove());
  input.addEventListener('change', () => {
    const file = input.files?.[0];
    input.remove();
    if (file) {
      onPick(file);
    }
  });
  input.click();
}

/** Drop a receipt anywhere on the page (computers). Returns whether a file is being dragged. */
export function useFileDrop(onDrop: (file: File) => void): boolean {
  const [dragging, setDragging] = useState(false);
  const latest = useRef(onDrop);
  useEffect(() => {
    latest.current = onDrop;
  }, [onDrop]);

  useEffect(() => {
    if (typeof window.addEventListener !== 'function') {
      return;
    }
    const hasFile = (event: DragEvent) => event.dataTransfer?.types.includes('Files') ?? false;
    // Without preventDefault the browser would leave the page to open the file.
    const over = (event: DragEvent) => {
      if (hasFile(event)) {
        event.preventDefault();
        setDragging(true);
      }
    };
    const leave = (event: DragEvent) => {
      if (event.relatedTarget === null) {
        setDragging(false);
      }
    };
    const drop = (event: DragEvent) => {
      if (!hasFile(event)) {
        return;
      }
      event.preventDefault();
      setDragging(false);
      const file = event.dataTransfer?.files[0];
      if (file) {
        latest.current(file);
      }
    };
    window.addEventListener('dragover', over);
    window.addEventListener('dragleave', leave);
    window.addEventListener('drop', drop);
    return () => {
      window.removeEventListener('dragover', over);
      window.removeEventListener('dragleave', leave);
      window.removeEventListener('drop', drop);
    };
  }, []);

  return dragging;
}
