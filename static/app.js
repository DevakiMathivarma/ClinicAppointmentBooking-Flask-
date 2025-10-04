// click ripple / tiny feedback
document.addEventListener('click', (e)=>{
  const b = e.target.closest('.btn');
  if(!b) return;
  b.style.transform='scale(.98)';
  setTimeout(()=> b.style.transform='',120);
});
