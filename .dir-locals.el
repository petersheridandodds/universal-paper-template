;; Directory-local settings for a paper directory.
;;
;; Tells Emacs's latex-mode which file is the wrapper (the main file),
;; so that work done in foo.body.tex is understood to belong to
;; foo_paper.tex.
;;
;; The wrapper is found by pattern, so this file needs no editing
;; when the paper is named or renamed.
;;
;; To configure: change the pattern below.
;; For example, "*_book.tex" for a book.
;; If several files match, the first in alphabetical order is used.
;;
;; Emacs asks once whether to trust the eval form;
;; answer ! to accept it for good.

((latex-mode
  . ((eval
      . (let* ((tmp-wrapper-pattern "*_paper.tex")
               (tmp-directory
                (locate-dominating-file default-directory ".dir-locals.el"))
               (tmp-wrappers
                (and tmp-directory
                     (file-expand-wildcards
                      (expand-file-name tmp-wrapper-pattern tmp-directory)))))
          (when tmp-wrappers
            (setq-local tex-main-file
                        (file-name-nondirectory (car tmp-wrappers)))))))))
