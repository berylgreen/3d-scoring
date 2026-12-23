(function () {
    'use strict';

    const STORAGE_KEY = 'scoring_theme';
    const VALID_THEMES = ['dark', 'light'];

    function normalizeTheme(theme) {
        return VALID_THEMES.includes(theme) ? theme : 'dark';
    }

    function readStoredTheme() {
        try {
            return normalizeTheme(window.localStorage.getItem(STORAGE_KEY));
        } catch (e) {
            return 'dark';
        }
    }

    function applyTheme(theme, options = {}) {
        const next = normalizeTheme(theme);
        const persist = options.persist !== false;
        const emit = options.emit !== false;

        document.documentElement.setAttribute('data-theme', next);
        document.documentElement.style.colorScheme = next;

        if (persist) {
            try {
                window.localStorage.setItem(STORAGE_KEY, next);
            } catch (e) {
                // 忽略隐私模式存储限制
            }
        }

        syncSwitchers(next);

        if (emit) {
            window.dispatchEvent(new CustomEvent('themechange', { detail: { theme: next } }));
        }
        return next;
    }

    function syncSwitchers(theme) {
        const current = normalizeTheme(theme || document.documentElement.getAttribute('data-theme'));
        document.querySelectorAll('[data-theme-option]').forEach((btn) => {
            const isActive = btn.getAttribute('data-theme-option') === current;
            btn.classList.toggle('is-active', isActive);
            btn.setAttribute('aria-pressed', isActive ? 'true' : 'false');
        });
    }

    function bindSwitchers() {
        document.querySelectorAll('[data-theme-option]').forEach((btn) => {
            if (btn.dataset.themeBound === '1') return;
            btn.dataset.themeBound = '1';
            btn.addEventListener('click', () => {
                const target = btn.getAttribute('data-theme-option');
                if (target) applyTheme(target);
            });
        });
        syncSwitchers(document.documentElement.getAttribute('data-theme'));
    }

    // 在 <head> 阶段立即同步应用，避免页面渲染闪烁 (FOUC)
    const initialTheme = readStoredTheme();
    document.documentElement.setAttribute('data-theme', initialTheme);
    document.documentElement.style.colorScheme = initialTheme;

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', bindSwitchers);
    } else {
        bindSwitchers();
    }

    // 多标签页主题实时同步
    window.addEventListener('storage', (event) => {
        if (event.key === STORAGE_KEY) {
            applyTheme(event.newValue || 'dark', { persist: false, emit: true });
        }
    });

    window.ScoringTheme = {
        get: () => normalizeTheme(document.documentElement.getAttribute('data-theme')),
        set: (theme) => applyTheme(theme),
        toggle: () => {
            const current = normalizeTheme(document.documentElement.getAttribute('data-theme'));
            return applyTheme(current === 'dark' ? 'light' : 'dark');
        },
        sync: bindSwitchers,
    };
})();
