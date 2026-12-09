
const yellow = '#f5c400';

// Data status unit dikirim langsung dari Flask berdasarkan database.
const dashboardData = window.dashboardData || {
  operating: 0,
  maintenance: 0,
  inactive: 0
};

// Grafik jam operasional belum diisi karena belum ada
// data riwayat operasional yang valid.
const usageCanvas = document.getElementById('usageChart');

if (usageCanvas && window.Chart) {
  new Chart(usageCanvas, {
    type: 'line',
    data: {
      labels: [],
      datasets: [{
        label: 'Jam Operasional',
        data: [],
        borderColor: yellow,
        backgroundColor: 'rgba(245,196,0,.14)',
        borderWidth: 3,
        pointRadius: 3,
        tension: .38,
        fill: true
      }]
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: { display: false }
      },
      scales: {
        x: {
          grid: { display: false },
          ticks: { color: '#60656d' }
        },
        y: {
          beginAtZero: true,
          grid: { color: '#eeeeee' },
          ticks: { color: '#60656d' },
          title: {
            display: true,
            text: 'Jam Operasional (Jam)'
          }
        }
      }
    }
  });
}

// Grafik status unit berdasarkan database.
const statusCanvas = document.getElementById('statusChart');

if (statusCanvas && window.Chart) {
  new Chart(statusCanvas, {
    type: 'doughnut',
    data: {
      labels: ['Beroperasi', 'Perawatan', 'Tidak Aktif'],
      datasets: [{
        data: [
          dashboardData.operating,
          dashboardData.maintenance,
          dashboardData.inactive
        ],
        backgroundColor: ['#29b45b', '#ffc400', '#f05b5b'],
        borderWidth: 0,
        hoverOffset: 5
      }]
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      cutout: '68%',
      plugins: {
        legend: { display: false }
      }
    }
  });
}

// Tombol menu sidebar.
document.getElementById('menuToggle')?.addEventListener('click', () => {
  document.getElementById('sidebar')?.classList.toggle('open');
});
