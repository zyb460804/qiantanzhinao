Component({
  properties: {
    confirmText: {
      type: String,
      value: '立即结账'
    },
    confirmSubText: {
      type: String,
      value: ''
    },
    confirmDisabled: {
      type: Boolean,
      value: false
    },
    vibrate: {
      type: Boolean,
      value: true
    },
    showDecimal: {
      type: Boolean,
      value: true
    }
  },

  data: {},

  methods: {
    _triggerVibrate: function (type) {
      if (!this.properties.vibrate) return;
      try {
        wx.vibrateShort({ type: type || 'light' });
      } catch (e) {
        // Fallback or headless environment
      }
    },

    onTapKey: function (e) {
      var val = e.currentTarget.dataset.val;
      if (val === undefined || val === null) return;
      this._triggerVibrate('light');
      this.triggerEvent('input', { value: String(val) });
    },

    onTapDelete: function () {
      this._triggerVibrate('light');
      this.triggerEvent('delete', {});
    },

    onTapClear: function () {
      this._triggerVibrate('light');
      this.triggerEvent('clear', {});
    },

    onTapConfirm: function () {
      if (this.properties.confirmDisabled) return;
      this._triggerVibrate('medium');
      this.triggerEvent('confirm', {});
    }
  }
});
