#set page(paper: "a4", margin: (x: 1.5cm, y: 1.2cm))
#set text(font: "Liberation Sans", size: 9.5pt, fill: rgb("#111827"))
#set par(justify: true, leading: 0.52em)

#let resume(body, name: "", email: "", phone: "", linkedin: "", github: "", location: "", summary: "", skills: (), experience: (), projects: (), education: (), achievements: ()) = [
  align(center)[
    #text(size: 16pt, weight: "bold", fill: rgb("#000000"))[#name] \
    #v(2pt)
    #text(size: 8.5pt, fill: rgb("#4b5563"))[#location | #email | #phone \
      #linkedin | #github]
  ]
  #v(4pt)
  #line(length: 100%, stroke: 0.5pt + rgb("#d1d5db"))
  #v(2pt)
  [== Professional Summary]
  #v(2pt)
  #summary
  #v(4pt)
  [== Technical Skills]
  #v(2pt)
  #for skill in skills [#skill #h(3pt)]
  #v(4pt)
  [== Work Experience]
  #v(2pt)
  #for job in experience [
    #grid(columns: (1fr, auto), [#text(weight: "bold")[#job.title] — #job.company], [#text(style: "italic")[#job.dates]])
    #v(1pt)
    #for point in job.bullets [- #point]
    #v(3pt)
  ]
  #if projects.len() > 0 [
    #v(4pt)
    [== Selected Projects]
    #v(2pt)
    #for project in projects [
      #grid(columns: (1fr, auto), [#text(weight: "bold")[#project.name]], [#text(style: "italic")[#project.dates]])
      #text(size: 8.5pt, fill: rgb("#374151"))[#for technology in project.technologies [#technology #h(2pt)]]
      #for point in project.bullets [- #point]
      #v(2pt)
    ]
  ]
  #if education.len() > 0 [
    #v(4pt)
    [== Education]
    #v(2pt)
    #for item in education [
      #grid(columns: (1fr, auto), [#text(weight: "bold")[#item.degree] — #item.institution], [#text(style: "italic")[#item.dates]])
      #item.cgpa \ 
      #for course in item.coursework [#course #h(2pt)]
    ]
  ]
  #if achievements.len() > 0 [
    #v(4pt)
    [== Achievements]
    #v(2pt)
    #for item in achievements [- #item]
  ]
]
