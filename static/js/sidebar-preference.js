try {
    if (localStorage.getItem('revy-sidebar') === 'compact') {
        document.documentElement.dataset.sidebar = 'compact';
    }
} catch {
    // Navigation is still available for browsers that disable local storage.
}
